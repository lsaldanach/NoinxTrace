# Operator hardening guide

[Operations](OPERATIONS.md) · [Security design](THREAT-MODEL.md) · [Local Compose](LOCAL-COMPOSE.md) · [Contracts](CONTRACTS.md)

This guide takes the loopback-only Compose stack of [Local Compose](LOCAL-COMPOSE.md) to an instance an operator can expose, rotate, back up, upgrade and recover. It covers one host. It makes no claim about availability, capacity or recovery time on your host: 3.6 records one local rehearsal of the database steps, and the objectives of 3.1 are candidates, not promises (see [Operations](OPERATIONS.md#set-limits-before-testing)). It does not authorize a deployment, a publication or any provider spend.

Every name in it is a placeholder: `trace.example.invalid` for the public host, `192.0.2.0/24` for the administration network, `203.0.113.10` for a second machine, and angle-bracket values for anything you generate. It links to the [threat model](THREAT-MODEL.md) rows it relies on instead of restating them.

Run the host command blocks in a dedicated Bash session on Linux, from the checkout root. The `sh -c` commands inside containers use the container shell.

## How to read this guide

Each recommendation carries one label.

| Label | Meaning |
| --- | --- |
| **Verified** | The setting, command or behavior exists in the stack NT-14 shipped and the work merged after it, and matches the code. The text says whether it was also run. |
| **Proposed** | A recommendation the repository does not provide or test. It may rely on a tool the repository does not ship, such as a proxy, a firewall or an encryption tool, or on the Docker daemon. Review it before relying on it. |
| **Gap** | A control an operator would expect that the shipped stack does not have. The guide does not describe it as available. |

Evidence from the original rehearsal, carried forward where the behavior still applies:

- **Run** means executed as a local server process, with the API's own environment variables, against a disposable PostgreSQL 16.2 holding synthetic data.
- **Config** means checked against the repository. The original rehearsal ran `docker compose config` on the base file. The revised command examples are marked **Proposed** where they have not been run.
- The original rehearsal had no Docker daemon. A later [local Compose walkthrough](LOCAL-COMPOSE.md#verified-walkthrough) exercised stack startup and failed-migration recovery. The labels below describe the evidence for each hardening procedure.
- The recovery rehearsal of section 3 runs in `apps/server/tests/db/test_recovery_db.py` with real `pg_dump` and `pg_restore` against disposable databases. It uses no Compose, no encryption tool and no second host.
- No proxy, firewall or second host was available. The proxy example has not been through its own configuration test.

`scripts/test_hardening.py` fails when this guide names a variable, route, command, service, port or limit that the code does not have, when a recommendation or a code block lacks a label, when a check lacks its expected result or failure meaning, and when a link, an anchor or a placeholder rule breaks.

## The stack as shipped

**Verified** by config unless noted.

| Property | Shipped value | Source |
| --- | --- | --- |
| Services | `db`, `migrate` (one-shot), `api`, `dashboard` | `docker-compose.yml` |
| Published ports | `127.0.0.1:8000` (API) and `127.0.0.1:3000` (dashboard). PostgreSQL has no port. | `docker-compose.yml`, `scripts/test_compose.py` |
| Networks | `database` is `internal`, so it has no outbound route. `db` and `migrate` sit only on it. `dashboard` sits only on `web`. | `docker-compose.yml` |
| Containers | Run without root (the dashboard as `node`, the rest as the invoking user's UID and GID), `read_only`, `cap_drop: ALL`, `no-new-privileges` | `docker-compose.yml` |
| PID limits | 200 each for `db`, `api` and `dashboard`, and 100 for `migrate`. The replicas overlay adds 200 each for `api-replica` and `runner`, and 100 for `entry`. | `docker-compose.yml`, `docker-compose.replicas.yml` |
| Credentials | Four files in `.compose-secrets/` (directory `0700`, files `0600`) mounted at `/run/secrets/`. The API gets only the runtime role password and the ingest pepper. | `docker-compose.yml`, `scripts/compose_secrets.py` |
| Database roles | `noinxtrace_owner` (schema owner, used by `migrate`) and `noinxtrace_runtime` (used by `api`; no DDL, no span update or delete, cannot delete ingest keys) | `compose/00-roles.sh`, `apps/server/container-migrate.py` |
| Server process | `uvicorn ... --no-proxy-headers --no-access-log`, one process listening on `0.0.0.0:8000` inside its container. The docs and schema routes are off. | `apps/server/Dockerfile`, `apps/server/app/main.py` |
| Loopback-only settings | `NOINXTRACE_COOKIE_SECURE=false`, `NOINXTRACE_ALLOWED_ORIGINS=http://127.0.0.1:3000`, `NOINXTRACE_ALLOWED_HOSTS=127.0.0.1,api` | `docker-compose.yml` |
| Operator listener | Off. Only `NOINXTRACE_METRICS_PORT` enables it. | `apps/server/app/core/settings.py` |
| Replay to a provider | Unreachable. The model allowlist is empty and Compose passes no provider variable. | `apps/server/app/provider_gateway.py` |
| Image pins | `postgres` and the Python, uv and Node base images are pinned by digest. | `apps/server/Dockerfile`, `apps/web/Dockerfile` |

The two published ports and the plain-HTTP cookie setting are for loopback only. The server refuses a non-loopback `http` origin and refuses `NOINXTRACE_COOKIE_SECURE=false` unless every allowed origin is loopback.

## 1. Expose the stack through a TLS reverse proxy

The stack has no TLS of its own. A reverse proxy on the same host terminates TLS and forwards to the two loopback ports.

### 1.1 What is public and what is never public

"Public" means reachable through the proxy. Each route still needs its own credential; see [Project access](THREAT-MODEL.md#project-access). **Verified** by config.

| Endpoint | Public? | Why |
| --- | --- | --- |
| `/` and the dashboard pages such as `/traces` | Yes, to `127.0.0.1:3000` | The browser UI. It sets its own CSP and `no-store` on trace pages. |
| `/v1/session`, `/v1/traces`, `/v1/traces/{trace_id}`, `/v1/metrics` | Yes, through the dashboard | The dashboard rewrites these and the routes marked below to the API, and no others (`apps/web/next.config.ts`). A rewrite is not method-specific. `/v1/metrics` here is the trace-metrics read route, not the operator listener. |
| `POST /v1/traces/search` | Yes, through the dashboard | Opt-in search (NT-20), with its own rewrite entry. The terms travel in the body and the access log in 1.3 omits bodies and queries. It needs a session cookie, an allowed `Origin`, the CSRF token and a project that opted in with `set-search --enable`. |
| `POST /v1/ingest` | Yes, to `127.0.0.1:8000` | SDK traffic with a bearer ingest key. The dashboard does not rewrite it. |
| `POST /otlp/v1/traces` | Only with `NOINXTRACE_OTLP_ENABLED=true` | Off by default. Same ingest key and quotas. |
| `/v1/datasets/{dataset_id}/revisions/{revision_id}`, `/v1/eval-runs/{run_id}` | Yes, through the dashboard | Reads for evaluation review, forwarded only for UUID identifiers. They need a session cookie. |
| `GET /v1/eval-runs` | Yes, through the dashboard | The run list of the evaluation page. It needs a session cookie. The dashboard answers any method but `GET` and `HEAD` on this path with `405`, so run submission is not forwarded (`apps/web/src/proxy.ts`). |
| `/v1/replay/preview`, `/v1/replay`, `/v1/replay/{replay_id}` | Yes, through the dashboard | Model replay. It needs an operator or administrator session, a project that opted in to search and replay, and a configured provider. The stack ships with no provider, so it answers `404`. The proxy example limits its `POST` requests. |
| `/v1/projects/{project_id}` and its ingest-key and trace-deletion routes | **Never** through the proxy | Administrator routes the dashboard does not forward. Use them on the loopback API port from the host (section 2). |
| `POST /v1/datasets`, `/v1/datasets/{dataset_id}/revisions`, `POST /v1/eval-runs`, `/v1/eval-runs/{run_id}/cancel`, `/v1/eval-runs/{run_id}/judgements` | **Never** through the proxy | Dataset writes, run submission, cancellation and the model judge. The dashboard does not forward them. Use the loopback API port. The dataset and revision lists are not forwarded either. |
| `/healthz`, `/readyz` | **Never** | Probes for the host. They answer anonymously. |
| The operator `GET /metrics` listener | **Never** | Plain HTTP, no authentication, bound to loopback or a private address. |
| PostgreSQL on `5432` | **Never** | No port is published. Do not add one. |
| Runner, debug or documentation routes | **Never** | The shipped stack has no separate runner: replay and model judge dispatch run in the API process and are off until you configure a provider (the judge also needs a per-project approval). The API has no debug routes and its docs and schema routes answer `404`. |
| `127.0.0.1:3000` and `127.0.0.1:8000` on a non-loopback address | **Never** | Keep the `127.0.0.1:` prefix in `ports`. |

### 1.2 Application settings for a public hostname

**Verified** (config). The API validates these at startup and refuses unsafe combinations without echoing a value.

| Variable | Value for a public host | Notes |
| --- | --- | --- |
| `NOINXTRACE_ALLOWED_ORIGINS` | `https://trace.example.invalid` | The exact origin the browser uses. Must be `https` outside loopback. It drives the login and CSRF origin check. |
| `NOINXTRACE_ALLOWED_HOSTS` | `trace.example.invalid,api,127.0.0.1` | Use exact hosts without ports, schemes or wildcards. `api` is the dashboard's internal upstream. `127.0.0.1` permits the host-only operator commands. Any other `Host` gets `403 forbidden`. |
| `NOINXTRACE_COOKIE_SECURE` | `true` | The default. The cookie is then `__Host-noinxtrace_session` with `Secure`, `HttpOnly`, `SameSite=Strict` and no `Domain`. |

**Proposed.** Save this override as `compose.remote.yml` locally without tracking it, as [Local Compose](LOCAL-COMPOSE.md#operation-and-verification) does for its failure override. The `logging` blocks cap container log size (see 1.6).

```yaml
services:
  api:
    environment:
      NOINXTRACE_ALLOWED_ORIGINS: https://trace.example.invalid
      NOINXTRACE_ALLOWED_HOSTS: trace.example.invalid,api,127.0.0.1
      NOINXTRACE_COOKIE_SECURE: "true"
    logging:
      driver: json-file
      options: {max-size: 10m, max-file: "5"}
  dashboard:
    logging:
      driver: json-file
      options: {max-size: 10m, max-file: "5"}
```

**Proposed.** Use the same project and ordered file list for every command on a public stack, including rotation, recovery and upgrades. Create `compose.pepper.yml` with `services: {}` if pepper rotation has never been configured. For an isolated loopback drill, use an empty remote override too. Include any additional operator overrides in this helper before bringing up the stack. Set `NT_STACK_PROJECT` to the existing Compose project name when transitioning an installed stack, so the invocation keeps its volume.

```bash
set -o pipefail
export NOINXTRACE_UID="$(id -u)" NOINXTRACE_GID="$(id -g)"
read -r -p 'Compose project name: ' NT_STACK_PROJECT
nt_compose() {
  docker compose --project-name "${NT_STACK_PROJECT:?Select the Compose project}" \
    -f docker-compose.yml -f compose.remote.yml -f compose.pepper.yml "$@"
}
nt_compose config --quiet
```

**Proposed** (not run: needs the Docker daemon). Stop the API and dashboard before rerunning migrations, as in Local Compose. `make secrets` only prepares missing secret files.

```bash
make secrets
nt_compose stop dashboard api && nt_compose up --build --detach --wait
```

### 1.3 Reverse proxy example

**Proposed.** nginx 1.25 or newer syntax. It was not run: no proxy binary was available. Run `nginx -t` before loading it and read it as an outline to adapt. Whatever proxy you use, cover these controls:

- TLS 1.2 and 1.3 only, one certificate for the one public name, and a rejected handshake for any other name. That is host validation at the edge.
- HSTS. The [dashboard README](../apps/web/README.md#response-headers) leaves it to this layer.
- Nothing on port 80. A redirect would first accept a plaintext `POST` that carries a bearer key.
- Body limits that match the API: `1m` equals the 1,048,576-byte ingest bound. Every other public route takes small JSON.
- Forwarded headers that the proxy sets itself and never passes through.
- An access log format without queries, headers or bodies. Error logs have separate rules (1.6).
- Rate limits before authentication. Bearer verification reads the database before quota admission, as the [ingest notes](../apps/server/app/api/v1/README.md#known-limits) say.

```nginx
# /etc/nginx/conf.d/noinxtrace.conf   (included in the http context)
log_format noinxtrace_minimal '$time_iso8601 $remote_addr $request_method $uri $status $body_bytes_sent $request_time';

map $request_method $noinxtrace_login_key { POST $binary_remote_addr; default ""; }
limit_req_zone $noinxtrace_login_key zone=noinxtrace_login:10m rate=1r/m;
limit_req_zone $binary_remote_addr zone=noinxtrace_ingest:10m rate=300r/m;
map $request_method $noinxtrace_replay_key { POST $binary_remote_addr; default ""; }
limit_req_zone $noinxtrace_replay_key zone=noinxtrace_replay:10m rate=30r/m;
limit_conn_zone $binary_remote_addr zone=noinxtrace_conn:10m;
limit_req_status 429;

# Any other name gets no certificate.
server {
    listen 443 ssl default_server;
    server_name _;
    ssl_reject_handshake on;
    access_log off;
    error_log /var/log/nginx/noinxtrace.error.log crit;
}

server {
    listen 443 ssl;
    server_name trace.example.invalid;

    ssl_certificate     /etc/ssl/noinxtrace/fullchain.pem;
    ssl_certificate_key /etc/ssl/noinxtrace/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_session_tickets off;
    server_tokens off;
    add_header Strict-Transport-Security "max-age=31536000" always;

    access_log /var/log/nginx/noinxtrace.access.log noinxtrace_minimal;
    error_log  /var/log/nginx/noinxtrace.error.log crit;

    client_header_timeout 10s;
    client_body_timeout   10s;
    client_max_body_size  32k;
    limit_conn noinxtrace_conn 20;

    # Upgrade window: create this file to answer 503 before any upstream call.
    if (-f /etc/nginx/noinxtrace.maintenance) { return 503; }

    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Forwarded-Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_connect_timeout 3s;
    proxy_read_timeout 30s;
    proxy_request_buffering on;
    proxy_cache off;

    location = /v1/ingest {
        client_max_body_size 1m;
        limit_req zone=noinxtrace_ingest burst=100 nodelay;
        proxy_pass http://127.0.0.1:8000;
    }

    # Enable only together with NOINXTRACE_OTLP_ENABLED=true.
    # location = /otlp/v1/traces {
    #     client_max_body_size 1m;
    #     limit_req zone=noinxtrace_ingest burst=100 nodelay;
    #     proxy_pass http://127.0.0.1:8000;
    # }

    location = /v1/session {
        limit_req zone=noinxtrace_login burst=1 nodelay;
        proxy_pass http://127.0.0.1:3000;
    }

    # Preview and confirmation can lead to a paid call. Status reads are not counted.
    location /v1/replay {
        limit_req zone=noinxtrace_replay burst=10 nodelay;
        proxy_pass http://127.0.0.1:3000;
    }

    # Everything else is the dashboard. It forwards only the /v1 routes listed in 1.1.
    location / {
        proxy_pass http://127.0.0.1:3000;
    }
}
```

Why these choices:

- **Forwarded headers.** The proxy overwrites `X-Forwarded-For` with `$remote_addr`. It never uses `$proxy_add_x_forwarded_for`, which appends to a value the client sent. The shipped API runs with `--no-proxy-headers` and the application never reads `X-Forwarded-For` ([Behind a reverse proxy](../apps/server/README.md#behind-a-reverse-proxy)), so it trusts no forwarded header. **Verified** by config. Keep it that way; see 1.4.
- **Host validation.** The proxy answers one name. The API checks `Host` again against `NOINXTRACE_ALLOWED_HOSTS`. In the proxy, `$host` is the validated server name.
- **Size limits.** The API bounds ingest to 1 MiB while it reads, small JSON bodies to 8,192 bytes and the replay body to 27,000 bytes. The proxy applies its limit first. The replay routes pass through it to the dashboard, within the `32k` default. Dataset writes are not forwarded.
- **Rate limits.** The login and replay limits count only `POST` requests, so status polling is not throttled. The numbers are starting points, not measurements. Set the ingest rate above the real traffic from one address, because many clients may share it. The per-project and per-key quotas of the application stay in force behind it.
- **Caching.** No proxy cache, CDN or shared cache on any path. The API and dashboard send `no-store` or `private, no-store`, and the [data path](THREAT-MODEL.md#data-path) rules exclude shared caches.

### 1.4 Forwarded-header trust and the login budget

**Verified** by config. The login throttle keys on the connection address the API sees. The dashboard rewrites `POST /v1/session` to `http://api:8000`, so the API sees the dashboard container address for every browser login. The shared address budget defaults to 20 attempts in 900 seconds, including successful logins. The per-account budget defaults to 5 attempts in that window and resets on success. A browser that signed in before presents a device cookie and is held against its own budget instead of these two ([Dashboard sessions](../apps/server/app/core/README.md#dashboard-sessions)). Ingest has separate project and key quotas.

**Gap.** An unauthenticated client can contribute enough attempts to exhaust the dashboard's shared budget and block logins from browsers that never signed in. Browsers with a device cookie for the account are not affected. The proposed edge limit of one POST per minute per client address, with one extra burst request, slows abuse. Multiple addresses or concurrent legitimate traffic can still exhaust the budget. The stack has no verified end-to-end client-address trust configuration for the dashboard hop.

### 1.5 Loopback binding and firewall

**Verified** by config. `docker compose config` shows `host_ip: 127.0.0.1` for both published ports, and `scripts/test_compose.py` requires the prefix on every mapping.

**Proposed.** Keep the loopback mappings. This nftables example filters traffic to the host itself. Allow ICMP and ICMPv6 for diagnostics, path MTU discovery and IPv6 neighbor discovery. Replace the administration network with yours. This example was not run.

```nft
table inet noinxtrace_host {
  chain input {
    type filter hook input priority 0; policy drop;
    iif "lo" accept
    ct state established,related accept
    ip protocol icmp accept
    meta l4proto ipv6-icmp accept
    ip saddr 192.0.2.0/24 tcp dport 22 accept
    tcp dport 443 accept
  }
}
```

Open `443/tcp` and your administration access. Do not open `80`, `3000`, `8000`, `5432` or a metrics port.

Docker can DNAT published ports before the routing decision, so forwarded traffic can traverse `FORWARD` without hitting this `input` chain. With Docker's iptables backend, put site-specific restrictions on external forwarding in `DOCKER-USER`, which runs before Docker's acceptance rules. Match the incoming external interface and account for DNAT when matching ports (use conntrack original destination fields when needed). Apply equivalent IPv6 policy where enabled. With Docker's native nftables backend there is no `DOCKER-USER` chain. Use a separate nftables forward base chain ordered before Docker's forward filtering to drop unwanted traffic. Preserve established traffic and required container paths. Check effective rules and verify from a second host (V04).

### 1.6 Payload-free logs

| Layer | Setting | Status |
| --- | --- | --- |
| API process | `--no-access-log`. The error middleware logs only the exception type and a request ID. It writes logins, throttling and ingest key changes with opaque IDs: the principal, the project and a short public ID prefix. It never logs a submitted username, a password or a key. A synthetic marker placed in the query string and body of ingest requests did not appear in the server output. | **Verified** (config and run) |
| Dashboard | Its output was not inspected. Cap its size with the `logging` block in 1.2, treat it as sensitive and do not forward it to a third party. | **Proposed** |
| Proxy | The `noinxtrace_minimal` access format logs time, address, method, path without query, status, size and duration. nginx error logs can include the request line (with query), host and referrer. Use `crit` to reduce exposure, restrict access and retention, and treat error logs as sensitive at every level. | **Proposed** |
| Container output | Docker keeps stdout and stderr on the host. The Compose files keep three files of 10 MB per service. Copy the events elsewhere if you need a longer history, and treat them as sensitive. | **Verified** by config |
| PostgreSQL | The stack sets no logging parameter. PostgreSQL 16.2 defaults to `log_min_messages = warning` and `log_statement = none`. `log_min_error_statement` can still log failed SQL text, so keep plaintext credentials out of SQL (2.6) and treat database logs as sensitive. The container image was not inspected. | **Verified** (historical 16.2 defaults check); **Proposed** (log handling) |

A client address in the proxy log can be personal data. Set its retention to what abuse handling needs.

## 2. Secrets and credential rotation

### 2.1 What exists

| Credential | Where it lives | If it leaks or is lost |
| --- | --- | --- |
| `postgres_password` | `.compose-secrets/`, mounted in `db` | Full database access. Rotate (2.6). |
| `owner_password` | `.compose-secrets/`, mounted in `db` and `migrate` | Schema and data changes. Rotate (2.6). |
| `runtime_password` | `.compose-secrets/`, mounted in `db` and `api` | The [runtime grants](../apps/server/app/db/README.md#runtime-grants): read and insert of trace data. Rotate (2.6). |
| `ingest_pepper` | `.compose-secrets/`, mounted in `api` | The HMAC key of ingest keys, cursors and replay tokens. Losing it ends every ingest key. A leak together with a database read helps forge keys. Rotate (2.5). |
| Capture encryption keys (optional) | A file you mount as described in [encryption](ENCRYPTION.md#configure-the-operator-key). | Losing them makes sealed content unrecoverable. For a leak, see [that procedure](ENCRYPTION.md#a-leaked-operator-key). |
| Ingest keys `nxt_<public id>_<secret>` | The client applications. The database keeps a keyed digest only. | Revoke the key (2.3). |
| Administrator password | An Argon2id hash in `principals` | Replace it (2.4). |

There is no separate "operator key" in the shipped stack. The operator signs in as an administrator with a password and a server-side session, and holds the credentials above. A separate operator-held key exists only if you enable [encryption of captured content](ENCRYPTION.md) for a project.

The optional [provider configuration](PROVIDERS.md#configure-the-api) mounts
the key as a private file on the API. The base stack has no provider key.

### 2.2 Handling rules

- **Verified** by config. `make up` creates the files with the right mode and owner, never replaces them, and the services read them as files (`*_FILE` variables). `/.compose-secrets/` is ignored by Git. Keep it out of images and shared storage.
- **Proposed.** Never put a secret in a command argument, a shell history line, a ticket or a chat. The runbooks below pass values on standard input, through a hidden prompt or through a private file.
- **Proposed.** Keep the administrator password in a password manager.

**Proposed** (the pattern is the one the shipped `db` healthcheck uses; not run: needs the daemon). A helper for the database commands in this guide:

```sh
dbsql() { nt_compose exec -T db sh -c 'PGPASSWORD=$(cat /run/secrets/postgres_password) psql -X -w -h 127.0.0.1 -U postgres -d noinxtrace -At --set=ON_ERROR_STOP=1'; }
```

### 2.3 Ingest key rotation and emergency revocation

These routes are not proxied (1.1). Run them on the host against the loopback API port. **Verified** (run, in this order: login, create, rotate, ingest with both keys, revoke, old key refused with `401`; as a server process with `NOINXTRACE_COOKIE_SECURE=true` and an `https` origin; the cookie jar was read by curl 8.21, which sends `Secure` cookies to a loopback `http` address).

`ORIGIN` must equal one of `NOINXTRACE_ALLOWED_ORIGINS`. The shipped file allows `http://127.0.0.1:3000`. A stack prepared as in 1.2 allows `https://trace.example.invalid`. Confirm the intended project's name and UUID in your operator records before choosing it. The cookie jar and the CSRF token authorize administrator actions, so keep the jar private and delete it when done. The Bash wrapper below is **Proposed**.

```bash
API=http://127.0.0.1:8000
ORIGIN=https://trace.example.invalid
set -o pipefail
login_body() (
  read -r -p 'Administrator username: ' ADMIN_USER </dev/tty || exit 1
  read -r -s -p 'Administrator password: ' ADMIN_PW </dev/tty || exit 1
  printf '\n' >&2
  printf '%s' "$ADMIN_PW" | python3 -c 'import json,sys; print(json.dumps(dict(username=sys.argv[1],password=sys.stdin.read())))' "$ADMIN_USER"
)
JAR="$(mktemp)" || exit 1
LOGIN="$(login_body | curl -fsS --noproxy '*' -c "$JAR" -X POST -H 'Content-Type: application/json' -H "Origin: $ORIGIN" -d @- "$API/v1/session")" \
  || { rm -f -- "$JAR"; exit 1; }
read -r -p 'Confirmed project UUID: ' PROJECT || { rm -f -- "$JAR"; exit 1; }
CSRF="$(printf '%s' "$LOGIN" | python3 -c '
import json,sys,uuid
session=json.load(sys.stdin)
project=str(uuid.UUID(sys.argv[1]))
if not any(m["project_id"] == project and m["role"] == "admin" for m in session["memberships"]):
    sys.exit("Selected project has no administrator membership")
print(session["csrf_token"])
' "$PROJECT")" || { rm -f -- "$JAR"; exit 1; }
unset LOGIN
```

**Routine rotation.** The successor is issued at once. The predecessor stays valid for `overlap_seconds` (default one day, at most 30 days). The successor's key appears once, in this response only. Send it to a private file, move it into your secret store and delete the file.

```sh
curl -fsS --noproxy '*' -b "$JAR" "$API/v1/projects/$PROJECT/ingest-keys" || exit 1
read -r -p 'Public ID of the key to replace: ' OLD_ID
KEYFILE="$(mktemp)" || exit 1
curl -fsS --noproxy '*' -b "$JAR" -X POST -H "Origin: $ORIGIN" -H "X-CSRF-Token: $CSRF" \
  -H 'Content-Type: application/json' -d '{"overlap_seconds":3600}' \
  "$API/v1/projects/$PROJECT/ingest-keys/$OLD_ID/rotate" > "$KEYFILE" \
  || { rm -f -- "$KEYFILE"; exit 1; }
```

1. Deliver the successor to the clients that hold the old key.
2. List the keys. `last_used_at` of the successor moves (it is refreshed at most every five minutes), and the predecessor stops being used.
3. Revoke the predecessor when every client has switched, or let its overlap end.
4. Check that the old key now answers `401` on ingest (check V17).

**Emergency revocation.** One request, no body. The next verification of that key fails. A request that already passed its final check can still finish.

```sh
curl -fsS --noproxy '*' -b "$JAR" -X POST -H "Origin: $ORIGIN" -H "X-CSRF-Token: $CSRF" \
  "$API/v1/projects/$PROJECT/ingest-keys/$OLD_ID/revoke"
```

When finished, end the session and delete the jar and any key file:

```sh
curl -sS --noproxy '*' -b "$JAR" -X DELETE -H "Origin: $ORIGIN" -H "X-CSRF-Token: $CSRF" "$API/v1/session"
rm -f -- "$JAR" "${KEYFILE:-}"
unset CSRF
```

The rotation cannot delete a key: the runtime role has no `DELETE` on `ingest_keys`, so a key ends by revocation or expiry. Keys leaked from a client app are covered by [Ingest key leaked](THREAT-MODEL.md#abuse-cases-and-verification); the purge by key or batch named there is not shipped.

### 2.4 Administrator password

**Verified** by config (the command is the one in [Local Compose](LOCAL-COMPOSE.md#first-administrator-and-secrets); not run: needs the daemon). It replaces the password, ends every session of that account and clears its lockout. Use the hidden prompts in a private terminal. `set-password --generate-password` prints the new password to the terminal.

```sh
nt_compose run --rm -it --no-deps migrate python -m app.cli set-password --username local-admin
```

The same command is the recovery when someone keeps an account locked on purpose ([Operational notes](../apps/server/README.md#operational-notes)).

### 2.5 Ingest pepper rotation

Changing the pepper replaces the HMAC key. Effects, **Verified** by config: ingest keys made under the old pepper keep working only while it is configured as the previous pepper, and pagination cursors and replay confirmation tokens stop validating at once. Dashboard sessions are not keyed by the pepper and stay valid.

The environment semantics are **Verified** (run, as a process): with a new pepper at version 2 and the old one as previous at version 1, an existing key still ingested, its rotated successor ingested, the predecessor with zero overlap was refused, and with the previous pepper removed the successor still ingested. A pepper shorter than 32 bytes stopped startup.

**Proposed** for routine rotation in Compose, because the shipped file sets no pepper version and mounts one pepper. This example moves from version 1 to 2. Use a fresh filename and a new version for each subsequent rotation. Create the new file with the same mode and owner as its siblings, with no line ending:

```bash
(umask 077; set -o noclobber; python3 -c 'import secrets;print(secrets.token_hex(32),end="")' > .compose-secrets/ingest_pepper_next) || exit 1
```

Update `compose.pepper.yml`, next to `compose.remote.yml`, then check it with `nt_compose config --quiet`:

```yaml
services:
  api:
    environment:
      NOINXTRACE_INGEST_KEY_PEPPER_FILE: /run/secrets/ingest_pepper_next
      NOINXTRACE_INGEST_KEY_PEPPER_VERSION: "2"
      NOINXTRACE_INGEST_KEY_PREVIOUS_PEPPER_FILE: /run/secrets/ingest_pepper
      NOINXTRACE_INGEST_KEY_PREVIOUS_PEPPER_VERSION: "1"
    secrets: [ingest_pepper, ingest_pepper_next]
secrets:
  ingest_pepper_next:
    file: ./.compose-secrets/ingest_pepper_next
```

1. Recreate the API with `nt_compose up --no-build --detach --wait --force-recreate api` and check that existing keys still ingest.
2. Rotate every ingest key (2.3) so its successor is made under version 2. Tell clients.
3. When every old key is rotated and its overlap ended, or revoked, delete the two `PREVIOUS` lines and recreate the API as above. Keep `NOINXTRACE_INGEST_KEY_PEPPER_VERSION: "2"` and its file until the next rotation. Any key still on version 1 stops authenticating.
4. Keep the old `ingest_pepper` file in your encrypted secrets backup until the last version-1 key is gone.

**Proposed for a suspected leak.** Enable proxy maintenance (4.1) and `nt_compose stop dashboard api` immediately to stop accepting the compromised pepper. Configure a fresh current pepper and version with **no previous pepper**. Remove every previous-pepper setting from the effective configuration before recreating the API. Keep maintenance enabled while revoking affected keys or rotating them with `{"overlap_seconds":0}` via 2.3. The key-management routes use an administrator session and can manage the old key by public ID even when its bearer token no longer authenticates. Distribute replacements and verify that old keys fail before reopening. Accept the ingest outage for clients until they have a replacement. Rotate database credentials too if they may have been exposed.

### 2.6 Database role passwords

**Proposed**, not run (needs the daemon and an interactive terminal). `00-roles.sh` runs only when PostgreSQL initializes an empty data directory, so replacing a file alone does not change a role. Close the proxy (4.1) and stop the API and dashboard. Generate a fresh 64-character lowercase hex password in your password manager, matching the secret-file format. Use psql `\password`, which prompts with echo off and sends an encrypted password verifier to PostgreSQL. A failed statement can still appear in logs, so protect the verifier and other diagnostics. Never substitute plaintext `ALTER ROLE ... PASSWORD` SQL. The example changes the runtime role. For another role, change both the role and the matching file (`noinxtrace_owner` and `owner_password`, or `postgres` and `postgres_password`).

```bash
nt_compose stop dashboard api || exit 1
nt_compose exec db sh -c 'PGPASSWORD=$(cat /run/secrets/postgres_password) psql -X -w -h 127.0.0.1 -U postgres -d noinxtrace --set=ON_ERROR_STOP=1 -c "\password noinxtrace_runtime"' || exit 1
(
  read -r -s -p 'Repeat the new role password for its secret file: ' NEW || exit 1
  printf '\n' >&2
  [[ $NEW =~ ^[0-9a-f]{64}$ ]] || exit 1
  printf '%s' "$NEW" > .compose-secrets/runtime_password
) || exit 1
nt_compose exec -T db sh -c 'PGPASSWORD=$(cat /run/secrets/runtime_password) psql -X -w -h 127.0.0.1 -U noinxtrace_runtime -d noinxtrace -c "SELECT 1"' || exit 1
nt_compose up --no-build --detach --wait
```

Overwrite the mounted file in place to preserve its inode and permissions. If the write or authentication check fails, keep maintenance on and correct the file from the password manager. If you cannot connect as `postgres`, use your database administrator recovery procedure. Open sessions of the changed role can survive the password change. End other sessions for that role if compromise is suspected. Reopen only after readiness and an authenticated smoke check succeed.

### 2.7 If you suspect a leak

| Suspected | Do |
| --- | --- |
| An ingest key | Revoke it (2.3), issue a successor to the legitimate client. |
| The administrator password or a session | `set-password` (2.4). It ends every session of the account. |
| The pepper, or a database dump together with the pepper | Use the leak procedure in 2.5. Skip overlap and disable the compromised pepper immediately. |
| A database password | 2.6. |
| The host | The host administrator is trusted by the [threat model](THREAT-MODEL.md). Rebuild the host, restore from a backup taken before the compromise (section 3) and rotate everything. |

## 3. Backups and recovery

### 3.1 What to back up

| Item | How | Custody |
| --- | --- | --- |
| The database | A logical dump in custom format (3.2) | Encrypted, off the host |
| `.compose-secrets/` (pepper above all) | An encrypted copy | Separate from the database backups and from their key. Without the pepper every ingest key must be reissued. |
| Capture encryption keys, if used | An encrypted copy | Separate from the database backups and from their key. Keep every key that a retained backup is wrapped under. [Loss is unrecoverable](ENCRYPTION.md#custody-and-loss). |
| Override files, proxy configuration, the record of the deployed commit | In a private repository or encrypted store | The certificate private key follows your certificate process |
| Container images | Not backed up. Rebuild from the recorded commit. | None |

**Proposed.** Use logical dumps. A copy of the `postgres_data` volume is only consistent with the stack stopped.

**Proposed** policy to adopt or change. None of it is enforced by the repository, and the recovery objectives are candidates to test, not promises.

| Topic | Candidate |
| --- | --- |
| Owner | One named operator answers for backups, the record of 3.3, the decryption identity and restore drills, with a named deputy. |
| Frequency | A full dump every day, and one before every upgrade, password rotation or pepper change. |
| Rotation | Keep 7 daily and 4 weekly copies, none older than 35 days. That stays below the 90-day minimum age of deletion markers. Keep the pre-upgrade copy until the next verified one. |
| Encryption identity | A new identity every year and after any suspected exposure. Keep the old one until the last copy encrypted to it has expired. Destroy copies made for an exposed identity once a new verified backup exists. |
| Recovery point objective | At most 24 hours of spans, accounts, datasets and job history. At most 1 hour for the record of deletions and revocations. |
| Recovery time objective | 4 hours from the decision to restore to a verified API, including a host that must be rebuilt. |
| Drill | A restore (3.4) every month and before each upgrade that changes the schema. Record the figures of 3.5. |

### 3.2 Create an encrypted dump

**Proposed** (the pipeline is unrun: `age` was not available, so encryption and decryption were never exercised; the `pg_dump` and `pg_restore` options are **Verified** by the rehearsal on PostgreSQL 16.2). Use `age` with a public recipient on the host and keep the decryption identity elsewhere. Stop every writer while recording the manifest and dumping, so the counts describe the same data: `nt_compose stop dashboard api`, and the replicas and runner if you run them. Select a private backup directory outside the checkout. A failed dump, encryption, manifest or checksum step removes the staging directory. Only a completed bundle is renamed into place.

**Proposed.** The manifest query, used here and again after a restore. It reads counts, job states and reserved amounts, never content:

```bash
nt_manifest() {
  printf '%s\n' \
    'SELECT version_num FROM public.alembic_version;' \
    'SELECT count(*) FROM public.traces;' \
    'SELECT count(*) FROM public.spans;' \
    'SELECT count(*) FROM public.ingest_keys;' \
    'SELECT count(*) FROM public.trace_deletions;' \
    'SELECT count(*) FROM public.eval_judgements;' \
    'SELECT state, count(*) FROM public.jobs GROUP BY state ORDER BY state;' \
    'SELECT coalesce(sum(held_units), 0), coalesce(sum(spent_units), 0) FROM public.project_job_budgets;' \
    | dbsql
}
```

**Proposed.**

```bash
(
  set -e -o pipefail
  umask 077
  read -r -p 'Absolute path to private backup directory: ' BACKUP_ROOT
  read -r -p 'age public recipient: ' AGE_RECIPIENT
  STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
  STAGE="$(mktemp -d "${BACKUP_ROOT:?}/.noinxtrace-$STAMP.XXXXXX")"
  trap 'rm -rf -- "$STAGE"' EXIT
  trap 'exit 1' HUP INT TERM
  nt_manifest > "$STAGE/manifest"
  git rev-parse HEAD >> "$STAGE/manifest"
  nt_compose exec -T db sh -c 'PGPASSWORD=$(cat /run/secrets/postgres_password) pg_dump -w -h 127.0.0.1 -U postgres -d noinxtrace --format=custom --no-owner --no-acl' \
    | age --recipient "${AGE_RECIPIENT:?}" --output "$STAGE/dump.age"
  test -s "$STAGE/dump.age"
  (cd "$STAGE" && sha256sum dump.age manifest > SHA256SUMS)
  mv -T -- "$STAGE" "$BACKUP_ROOT/noinxtrace-$STAMP"
)
```

`--no-owner --no-acl` leave ownership and grants to the restore target, where `migrate` applies the runtime grants.

**Proposed.** On the isolated validation host, set `BACKUP_DIR` to the transferred bundle and `AGE_IDENTITY` to the separately held identity file. Verify the checksums, decrypt the entire archive, and list its PostgreSQL table of contents. The final `cat` lets `age` check the full encrypted stream even if `pg_restore --list` finishes after reading only the archive header and table of contents. Check for the schema and data entries you expect. Listing validates the table of contents. A restore drill (3.4) tests the data itself. Keep the previous known-good backup until the new one is validated.

```bash
(
  set -e -o pipefail
  cd "${BACKUP_DIR:?Select the backup bundle}"
  sha256sum --check SHA256SUMS
  age --decrypt --identity "${AGE_IDENTITY:?Select the identity file}" dump.age \
    | { pg_restore --list && cat >/dev/null; }
)
```

### 3.3 Off-host custody

**Proposed.**

- Copy backups to storage on another host and under another account. A copy on the same machine does not survive its loss.
- Keep the decryption identity apart from the host and from the backup store, with a named holder and a second copy for loss.
- Keep a record of deletions and revocations outside the database and protect it like other operator records. A restore needs it, because the copy predates whatever changed after it. Export it after each accepted deletion or revocation where you can, and at least as often as the recovery point objective of 3.1. The record also includes rotated keys: a restored predecessor would otherwise lose its expiry.
- A backup holds the same content as the database, so protect it as the [data path](THREAT-MODEL.md#data-path) does. Expire copies on their own schedule: deleted or purged data stays in backups until they expire. Keep them for less than the deletion marker age and keep the marker record described in [retention and deletion](OPERATIONS.md#retention-and-deletion). A deletion accepted after the last marker export and before a failure reappears on restore.
- Record backup ID, commit and schema revision together. Alert when no new backup arrived.
- Test decryption and a restore (3.4) on a schedule. An untested backup is a guess.

**Proposed** (the two queries were **Verified** by run; the files and their custody were not exercised):

```bash
(
  set -e -o pipefail
  umask 077
  printf 'SELECT project_id, trace_id FROM public.trace_deletions;\n' | dbsql > "${RECORD_DIR:?Select the record directory}/markers.new"
  printf 'SELECT project_id, public_id FROM public.ingest_keys WHERE revoked_at IS NOT NULL OR rotated_at IS NOT NULL;\n' | dbsql > "$RECORD_DIR/revocations.new"
  # Append to what is already recorded: purged rows must not leave the record.
  for NAME in markers revocations; do
    cat "$RECORD_DIR/$NAME.new" >> "$RECORD_DIR/$NAME"
    sort -u -o "$RECORD_DIR/$NAME" "$RECORD_DIR/$NAME"
    rm -- "$RECORD_DIR/$NAME.new"
  done
)
```

### 3.4 Restore into isolation

**Proposed overall.** The steps below were not run as Compose commands. Their database part is **Verified** (run) by the rehearsal (3.6): dump and restore with the options shown, the runtime role shut out, migrations and grants, the reconciliation commands, and reads through the runtime role afterwards. `age`, `nt_compose`, `dbsql` and the shell loops were not run.

The copy is older than the system it replaces. Jobs it lists as pending may have been sent since, and keys, deletions and sessions it lists may have ended. So the role of the API loses its right to connect before any data arrives, and gets it back only after reconciliation.

For a drill, use an isolated host or virtual machine with no inbound exposure and outbound traffic denied by default. Use a separate checkout at the commit in the manifest, and restore the secret files and overrides from their separate custody. For production recovery, keep the proxy in maintenance (4.1), stop the old stack with `nt_compose stop`, and preserve its volume for investigation or rollback. Use a separate checkout and a new Compose project for the recovery, even on the original host. Confirm the project name is unused (`docker compose ls --all`) and that its `<project>_postgres_data` volume is absent (`docker volume ls`). The base file reuses an existing volume for the same project. Select the new name in 1.2 before building the images or starting services. Make images available under the new project's tags before cutting outbound access. Apply the backup validation in 3.2 before restoring. Define `dbsql` (2.2) and `nt_manifest` (3.2) in the recovery shell. Stop the old stack first: a request it has already sent can still finish there.

The checkout must contain the `quarantine-outbound` and `revoke-key` commands. For a copy taken at an older commit, use the current checkout: its `migrate` upgrades the copy, so the comparison shows differences. The block prints them and continues only after you type `reviewed`. Expect the schema revision and the count lines of tables added since; treat any other difference as a failed restore. Quarantine and reconciliation run either way.

If you run [more than one API instance](OPERATIONS.md#run-more-than-one-api-instance), stop every API replica, the runner and the entry of the old stack: `stop` without the replica Compose file leaves `api-replica`, `runner` and `entry` running. Start none of them on the recovery project until the recorded deletions below are reapplied and drained.

```bash
(
  set -e -o pipefail
  # Both records must be readable before anything starts.
  test -r "${REVOCATIONS:?Select the newest revocation record}"
  test -r "${MARKERS:?Select the newest marker record}"
  UNKNOWN_KEYS=() SKIPPED_MARKERS=() PROJECTS=()
  # Start only the database in the new project and confirm an empty public schema.
  nt_compose up --no-build --detach --wait db
  TABLES="$(printf "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public';\n" | dbsql)"
  test "$TABLES" = 0
  # Shut the API and runner role out until the copy is reconciled.
  printf 'REVOKE CONNECT ON DATABASE noinxtrace FROM noinxtrace_runtime;\n' | dbsql
  CAN_CONNECT="$(printf "SELECT has_database_privilege('noinxtrace_runtime', 'noinxtrace', 'CONNECT');\n" | dbsql)"
  test "$CAN_CONNECT" = f
  # Restore as the schema owner, then apply its migrations and runtime grants.
  age --decrypt --identity "${AGE_IDENTITY:?Select the identity file}" "${BACKUP_DIR:?Select the backup bundle}/dump.age" \
    | nt_compose exec -T db sh -c 'PGPASSWORD=$(cat /run/secrets/postgres_password) pg_restore -w -h 127.0.0.1 -U postgres -d noinxtrace --single-transaction --exit-on-error --no-owner --no-acl --role=noinxtrace_owner'
  nt_compose run --rm --no-deps migrate
  # Compare with the manifest before anything changes the copy.
  if ! diff <(nt_manifest) <(sed '$d' "$BACKUP_DIR/manifest"); then
    read -r -p 'The copy differs from its manifest. Type "reviewed" to continue: ' ANSWER </dev/tty
    test "$ANSWER" = reviewed
  fi
  printf 'DELETE FROM public.sessions;\n' | dbsql
  # Hold unfinished provider work and turn replay and judging off.
  nt_compose run --rm --no-deps -T migrate python -m app.cli quarantine-outbound --apply </dev/null
  # The record holds one "project_id|public_id" line per revoked or rotated key.
  # A damaged line stops here. A key the copy does not have is listed at the end.
  while IFS='|' read -r PROJECT KEY || [[ -n $PROJECT ]]; do
    OUT="$(nt_compose run --rm --no-deps -T migrate python -m app.cli revoke-key \
      --project-id "$PROJECT" --public-id "$KEY" --apply </dev/null)"
    printf '%s\n' "$OUT"
    if [[ $OUT == *'no such key'* ]]; then UNKNOWN_KEYS+=("$PROJECT|$KEY"); fi
  done <"$REVOCATIONS"
  # Reapply recorded deletions while nothing can read the restored rows.
  # The record holds one "project_id|trace_id" line per marker. A project created
  # after the backup is not in the copy: only that error is skipped and listed.
  while IFS='|' read -r PROJECT TRACE || [[ -n $PROJECT ]]; do
    if OUT="$(nt_compose run --rm --no-deps -T migrate python -m app.cli reconcile-deletion \
      --project-id "$PROJECT" --trace-id "$TRACE" --apply </dev/null 2>&1)"; then
      PROJECTS+=("$PROJECT")
    elif [[ $OUT == *'error: No such project'* ]]; then
      SKIPPED_MARKERS+=("$PROJECT|$TRACE")
    else
      printf '%s\n' "$OUT" >&2
      exit 1
    fi
  done <"$MARKERS"
  for PROJECT in $(printf '%s\n' "${PROJECTS[@]}" | sort -u); do
    nt_compose run --rm --no-deps -T migrate python -m app.cli retention \
      --project-id "$PROJECT" --class deletions --batches 10000 --apply </dev/null
  done
  printf 'Recorded keys that are not in the copy: %s\n' "${#UNKNOWN_KEYS[@]}"
  printf '  %s\n' "${UNKNOWN_KEYS[@]}"
  printf 'Markers skipped because the project is not in the copy: %s\n' "${#SKIPPED_MARKERS[@]}"
  printf '  %s\n' "${SKIPPED_MARKERS[@]}"
)
```

Every `deletions` run must end with `Idle.`; run it again otherwise. Check both lists the block prints at its end. Each entry must be a key or a project created after the backup, according to your operator records. Anything else means the record or the backup is wrong: stop. The restored age boundaries are those of the backup, so now run the `traces` and `datasets` [retention classes](OPERATIONS.md#retention-and-deletion) for every project, each with that project's own `--days`, until idle. Deletions accepted after the last export are not in the record and their traces are back: see the [window](OPERATIONS.md#retention-and-deletion). The same applies to revocations: if the record may be incomplete, revoke every key and issue new ones.

An older backup also brings back older passwords, accounts, memberships and search settings. **Proposed.** Reapply them from an independent record kept outside the database now, as owner, while the API still cannot connect. Replace the placeholders, and repeat each line as needed:

```sh
# Recorded revocations must read as revoked.
printf 'SELECT public_id, revoked_at IS NOT NULL FROM public.ingest_keys ORDER BY public_id;\n' | dbsql
# Passwords reset since the backup.
nt_compose run --rm -it --no-deps migrate python -m app.cli set-password --username '<username>'
# Accounts disabled since the backup.
printf "UPDATE public.principals SET disabled_at = now() WHERE username = '<username>' AND disabled_at IS NULL;\n" | dbsql
# Memberships removed, or lowered to viewer, since the backup.
printf "DELETE FROM public.memberships WHERE project_id = '<project-uuid>' AND principal_id = (SELECT id FROM public.principals WHERE username = '<username>');\n" | dbsql
printf "UPDATE public.memberships SET role = 'viewer' WHERE project_id = '<project-uuid>' AND principal_id = (SELECT id FROM public.principals WHERE username = '<username>');\n" | dbsql
# Projects whose search text was purged since the backup.
nt_compose run --rm --no-deps migrate python -m app.cli set-search --project-id '<project-uuid>' --disable
```

Each SQL statement must report the rows you expect (`UPDATE 1`, `DELETE 1`); `0` means a wrong name or an account that is not in the copy. Apply a pepper removal or rotation (2.5) to the recovery configuration now, so the API never starts with a retired pepper. If the record is missing or incomplete, keep the instance quarantined until restored credentials are invalidated and access and data have been reconciled. Only then let the runtime role connect and start the API:

```bash
printf 'GRANT CONNECT ON DATABASE noinxtrace TO noinxtrace_runtime;\n' | dbsql || exit 1
nt_compose up --no-build --detach --wait api
```

What the two commands do (**Verified** by run):

- `quarantine-outbound` moves every `queued`, `leased` or `dispatching` job to `uncertain`, except an offline evaluation with a zero ceiling. That covers every replay and model judge job, whatever its ceiling, and any operation added later. No worker claims it, a lease taken before the backup no longer works, repeating the request returns the same handle without a send, and the reservation stays held. For a job that had not dispatched in the copy, `dispatched_at` is the time of this step. Offline evaluations stay runnable. It also turns replay off (`replay_enabled`) and judging off (`judge_model` set to `NULL`) for every project, and prints how many of each. A held judge job has no verdict, and its case cannot be judged again until the job is settled.
- `revoke-key` revokes one key and logs the revocation with the first 8 characters of its public ID. It exits `2`, changing nothing, unless the public ID is exactly 32 lowercase hexadecimal digits, so a damaged record line is not taken for an unknown key. A key issued after the backup is not in the copy, which the command reports with exit `0`: its client needs a new key.

Spend made after the backup is missing from the restored budgets. Before
reenabling replay or judging, settle each [uncertain job](PROVIDERS.md#uncertain-jobs)
from provider evidence. Use [`set-budget`](PROVIDERS.md#approve-a-project-and-set-its-budget)
to lower the ceiling by any other spend billed in the gap. If the command
refuses the lower limit, keep outbound work off. Recover the approved judge
model from your own record before using `set-judge`. Jobs submitted after
the backup are missing from the copy, so a client may submit them again.

Stop on any failure and keep maintenance enabled. For a retry, select another fresh project and volume. Loading schema and data together into an empty database avoids the dataset publication checks that apply to a data-only import into a migrated schema. [Schema recovery notes](../apps/server/app/db/migrations/README.md#rollback-and-recovery).

Keep maintenance enabled and the API available only to the operator until the checks of 3.5 pass. Rotations that need an administrator session (2.3) happen in that window.

### 3.5 Verify the restore

Compare against the manifest (counts at backup time) and the [recovery table](OPERATIONS.md#lifecycle-and-recovery):

**Proposed.** After reconciliation the job states and counts differ from the manifest: that comparison belongs before it, as 3.4 does.

```sh
nt_manifest
curl -sS --noproxy '*' http://127.0.0.1:8000/readyz
```

For a drill, run checks V08 to V20 against the isolated copy using synthetic data. Record the backup ID, commit, revision, time from the decision to a verified API, data lost since the backup (the time between the dump and the failure, and the age of the record of 3.3), checks passed and deviations. When finished, verify that the selected project is the disposable drill project and remove the copy:

```sh
nt_compose down --volumes
```

For production recovery, start the dashboard with `nt_compose up --no-build --detach --wait dashboard` after reapplying revocations and access changes. Verify readiness, scoped access, and the revocations on the recovery project while the proxy remains closed. Only then remove `/etc/nginx/noinxtrace.maintenance`, check the public routes, and resume traffic. Keep the old project stopped and retain its volume until the recovery is accepted.

### 3.6 Rehearsal results

**Verified** (run). The rehearsal seeds synthetic data, dumps it, then deletes a trace and revokes a key on the source, and recovers into a new database. It checks that the row contents of every table, the schema revision, constraint validation, owners and privileges match the source; that the runtime role cannot read before reconciliation; that the deleted traces and the revoked key stay gone after it, including a judge verdict derived from a deleted capture; that old sessions fail; that no held replay or judge job can be sent, not even after judging is enabled again; and, as a control, that a worker on the same copy without quarantine would send two replay and two judge jobs again. The provider is a local double.

[How to run it](../apps/server/app/db/migrations/README.md#recovery-rehearsal), including a larger volume.

Measured on one local machine (Windows 11, Intel i7-13620H, 24 GB, PostgreSQL 16.2 over loopback), with other work running on it, three runs seeded with 20,000 extra synthetic spans. Each had 20,004 spans, a database of 63 to 65 MB and a dump of 4.2 MB, unencrypted, at schema `0013_judge`:

| Step | Range |
| --- | --- |
| `pg_dump` | 0.7 to 3.5 s |
| `pg_restore` in one transaction | 3.4 to 6.0 s |
| From shutting the runtime role out to reconciled and readable (restore, migrations and grants, reconciliation) | 8.7 to 14.9 s |

What this does not measure: decryption, transfer of the copy from another host, building images, a rebuilt host, a large database, or the operator's own steps. The data gap of a real loss is everything since the last dump; the rehearsal shows the categories, not a duration.

## 4. Upgrade and rollback

### 4.1 Before

- **Proposed.** Take a backup with a manifest (3.2) and keep it until the next verified one. Have restored one backup (3.4) at least once.
- **Proposed.** Record the running commit and schema revision: `git rev-parse HEAD` and `printf 'SELECT version_num FROM public.alembic_version;\n' | dbsql`.
- **Proposed.** Read the diff of `apps/server/app/db/migrations`, `apps/server/container-migrate.py`, `docker-compose.yml`, `compose/` and the release notes. Note any migration that the [schema notes](../apps/server/app/db/migrations/README.md#rollback-and-recovery) say loses data on downgrade.
- **Proposed.** Close the proxy: `touch /etc/nginx/noinxtrace.maintenance && nginx -s reload`. The 503 answers before any upstream call.

### 4.2 Upgrade

**Verified** by config. The Compose dependencies require the one-shot `migrate` service (`alembic upgrade head` and runtime grants) to exit 0 before starting the API. The dashboard starts only after API readiness. **Proposed** (not run). With maintenance enabled, stop the API and dashboard before switching to the reviewed revision. Keep the deployed project name, secret files and full override list, then build and start as in 1.2.

```sh
nt_compose stop dashboard api || exit 1
# From the reviewed revision, with the same project and configuration:
nt_compose up --build --detach --wait
nt_compose ps -a migrate
```

### 4.3 Rollback decision point

With the proxy still closed, decide here, before ingest resumes. The point of no return is reopening ingest: a restore after that loses the spans accepted since the backup. Application code rolled back alone cannot undo a schema change or an external call ([Operations](OPERATIONS.md#lifecycle-and-recovery)).

| Observation | Meaning | Action |
| --- | --- | --- |
| `migrate` exited nonzero and `api` is not running | The upgrade failed. Read the schema revision: it says where it stopped. An upgrade starting at `0004_ingest_fingerprint` or later runs in one transaction and returns to its start. One that crosses `0004_ingest_fingerprint` commits part of the work before it (the revision can read `0003_sessions` while the new column exists). If the revision is already the new head, the migrations succeeded and the grants failed. **Verified** (run) for the first two. | Keep writers stopped and read `nt_compose logs migrate`. Preferred: fix the cause and retry 4.2, which is safe to repeat. If the revision equals the recorded one, you may return to the recorded commit and run 4.2. If it does not, or integrity is uncertain, restore the pre-upgrade backup into a new project (3.4). **Proposed**. |
| `migrate` exited 0, `/readyz` is `ready`, checks V08 to V19 pass | The new version is healthy. | Remove the maintenance file, reload the proxy, run V01 to V07 and V10 to V12 again. |
| `migrate` exited 0 but the API is not ready or a check fails | The schema moved and the code is not healthy. | Prefer a forward fix. Do not run `alembic downgrade` on a database whose data you need: several downgrades drop tables (ingest keys, accounts, datasets, replay results, job history), as the [schema notes](../apps/server/app/db/migrations/README.md#rollback-and-recovery) list. If schema integrity is uncertain, restore the verified backup (3.4) and accept the loss since it. |
| A fault appears after ingest resumed | New data exists that a restore would lose. | Forward fix first. Restore only if integrity is in doubt, then reapply revocations and purges (3.4). |

### 4.4 After

**Proposed.** Run the checklist, record the new commit and revision, take a fresh backup, and only then expire the pre-upgrade backup.

## 5. Synthetic verification checklist

Run it against a fresh install on a disposable host, with synthetic data only. Use the helper in 1.2 to start the stack. To create the first administrator at the hidden prompts, follow [Local Compose](LOCAL-COMPOSE.md#first-administrator-and-secrets) and use `nt_compose` for the invocation. Checks marked **Remote** need the proxy of 1.3 and the settings of 1.2. For a local rehearsal, make a short-lived self-signed certificate for the placeholder name (**Verified**, run):

```sh
openssl req -x509 -newkey rsa:2048 -nodes -days 7 -subj "/CN=trace.example.invalid" \
  -addext "subjectAltName=DNS:trace.example.invalid" -keyout privkey.pem -out fullchain.pem
```

Install both files where the proxy configuration expects them, mode `0600` for the key, and delete them after the rehearsal. Checks use these shell values:

```sh
API=http://127.0.0.1:8000
PUBLIC=https://trace.example.invalid
RESOLVE="--resolve trace.example.invalid:443:127.0.0.1 --cacert fullchain.pem"
```

Checks that need an administrator session or an ingest key use the login snippet and key from 2.3. `ORIGIN` is the value of `NOINXTRACE_ALLOWED_ORIGINS`.

#### V01 The Compose file is valid and publishes loopback only

```sh
export NOINXTRACE_UID="$(id -u)" NOINXTRACE_GID="$(id -g)"
nt_compose config | grep -E 'host_ip|published'
```

- **Expect**: exactly two `host_ip: 127.0.0.1`, with published ports `8000` and `3000`.
- **Failure means**: `required variable NOINXTRACE_UID is missing` means the exports are absent. Another `host_ip`, or none, means a port is published on every interface: stop and fix before exposure.
- **Status**: **Verified** (base config in the original rehearsal); **Proposed** for the merged operator config.

#### V02 No credential appears in the resolved configuration

```sh
nt_compose config | awk '$1 ~ /(PASSWORD|PEPPER)[A-Z_]*:$/ && $1 !~ /(_FILE|_VERSION):$/ {print $1}'
```

- **Expect**: no output.
- **Failure means**: a credential is set as a plain environment value, visible in `docker inspect` and process listings. Move it to a secret file.
- **Status**: **Verified** (base config in the original rehearsal); **Proposed** for the merged operator config.

#### V03 Only loopback and the proxy listen on the host

```sh
ss -ltn
```

- **Expect**: `127.0.0.1:3000` and `127.0.0.1:8000` only on those ports, `443` on the configured public interfaces, and nothing on `5432`, `9101` or `80`.
- **Failure means**: a service listens beyond loopback. Find the mapping or the proxy block that opens it.
- **Status**: **Proposed** (needs a running stack).

#### V04 The application ports are closed from another machine

```sh
for port in 80 3000 8000 5432 9101; do nc -4 -vz -w 3 203.0.113.10 "$port"; done
# Also check the host's IPv6 address if IPv6 is routed there.
for port in 80 3000 8000 5432 9101; do nc -6 -vz -w 3 2001:db8::10 "$port"; done
```

Run from a second machine with the host's addresses in place of the placeholders. Confirm HTTPS reaches that same host by running V05 with its address in `RESOLVE`.

- **Expect**: each listed port is refused or times out. The HTTPS endpoint on `443` answers.
- **Failure means**: inspect the effective Compose mappings (V01), host listeners and Docker forwarding rules (1.5). An `INPUT` policy alone does not verify forwarded-port isolation.
- **Status**: **Proposed** (needs a second host).

#### V05 TLS works and the dashboard answers (Remote)

```sh
curl -sS $RESOLVE -o /dev/null -w '%{http_code} %{ssl_verify_result}\n' "$PUBLIC/traces"
```

- **Expect**: `200 0`.
- **Failure means**: a nonzero verify result is a certificate or name mismatch. `502` means the dashboard is not up on `127.0.0.1:3000`.
- **Status**: **Proposed** (needs the proxy).

#### V06 Another name gets no certificate, and plaintext is not served (Remote)

```sh
curl -sS --max-time 5 --resolve other.example.invalid:443:127.0.0.1 --cacert fullchain.pem "https://other.example.invalid/" ; echo "exit $?"
curl -sS --max-time 5 --resolve trace.example.invalid:80:127.0.0.1 "http://trace.example.invalid/" ; echo "exit $?"
```

- **Expect**: a TLS handshake error for the other name, and refusal or timeout on port 80.
- **Failure means**: the default server block is missing and the proxy answers a name it should not, or port 80 serves content that could carry a bearer key.
- **Status**: **Proposed** (needs the proxy).

#### V07 The probes and the API docs are not public (Remote)

```sh
curl -sS $RESOLVE -o /dev/null -w '%{http_code}\n' "$PUBLIC/readyz"
curl -sS $RESOLVE -o /dev/null -w '%{http_code}\n' "$PUBLIC/v1/projects/00000000-0000-4000-8000-000000000000/ingest-keys"
```

- **Expect**: `404` for both.
- **Failure means**: a route the guide lists as never public reaches the API. Check the `location` blocks.
- **Status**: **Proposed** (needs the proxy).

#### V08 The API rejects another Host

```sh
curl -sS --noproxy '*' -o /dev/null -w '%{http_code}\n' -H 'Host: attacker.example.invalid' "$API/healthz"
```

- **Expect**: `403`.
- **Failure means**: `NOINXTRACE_ALLOWED_HOSTS` is too wide or the check is bypassed. Do not expose the instance.
- **Status**: **Verified** (run).

#### V09 Liveness and readiness

```sh
curl -sS --noproxy '*' "$API/healthz"; echo
curl -sS --noproxy '*' "$API/readyz"; echo
```

- **Expect**: `ok`, then `ready`.
- **Failure means**: `unavailable` (503) on `/readyz` means the database is unreachable, the revision is not the code's head, or the runtime role lacks `SELECT` on `alembic_version`. Check `nt_compose logs migrate api` for the readiness reason and treat the output as sensitive.
- **Status**: **Verified** (run).

#### V10 Docs and schema routes are off

```sh
curl -sS --noproxy '*' -o /dev/null -w '%{http_code} ' "$API/docs"; curl -sS --noproxy '*' -o /dev/null -w '%{http_code}\n' "$API/openapi.json"
```

- **Expect**: `404 404`.
- **Failure means**: the application was built or started differently from the shipped factory.
- **Status**: **Verified** (run).

#### V11 The operator metrics listener is off, and private when on

```sh
curl -sS --noproxy '*' --max-time 3 http://127.0.0.1:9101/metrics ; echo "exit $?"
```

- **Expect** (default): a connection failure, exit 7. In the shipped Compose the API's loopback is its container's own, so the listener is unreachable from the host even when enabled.
- **Failure means**: something answers on `9101`. Find it and stop it. Never publish this port.
- **Status**: **Verified** (config for the default; run for the listener).

When you enable the listener, **Proposed** for Compose: add `NOINXTRACE_METRICS_PORT: "9101"` to the `api` environment of an override and scrape from inside the container:

```sh
nt_compose exec -T api python -c "from urllib.request import urlopen; print(urlopen('http://127.0.0.1:9101/metrics', timeout=3).read().decode())"
```

- **Expect**: series such as `noinxtrace_ingest_spans_total`, `noinxtrace_ingest_rejected_requests_total`, `noinxtrace_request_duration_seconds_count` and `noinxtrace_db_pool_in_use_connections`. As a process (**Verified**, run), a request with another `Host` and a request for another path both got `404`.
- **Failure means**: no series means the listener did not start (check the API log for the setting error). There is no job-queue series (see the gaps in section 6).

#### V12 An oversized body is refused

```bash
(
  set -e -o pipefail
  BIG="$(mktemp)"
  trap 'rm -f -- "$BIG"' EXIT
  head -c 1100000 /dev/zero | tr '\0' a > "$BIG"
  curl -sS --noproxy '*' -w ' %{http_code}\n' -X POST -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' --data-binary @"$BIG" "$API/v1/ingest"
)
```

- **Expect**: `{"code":"payload_too_large",...} 413`. Through the proxy, a `413` from the proxy itself comes first.
- **Failure means**: a `200` or a timeout means the bound is not enforced where you think. The ingest bound is 1,048,576 bytes.
- **Status**: **Verified** (direct API response in the original rehearsal); **Proposed** (revised wrapper and proxy check).

#### V13 Ingest without a key is refused

```sh
curl -sS --noproxy '*' -w ' %{http_code}\n' -X POST -H 'Content-Type: application/json' -d '{}' "$API/v1/ingest"
```

- **Expect**: `{"code":"unauthenticated",...} 401`.
- **Failure means**: the route accepts unauthenticated writes. Stop.
- **Status**: **Verified** (run).

#### V14 A cross-origin login is refused

```sh
curl -sS --noproxy '*' -w ' %{http_code}\n' -X POST -H 'Content-Type: application/json' -H 'Origin: https://other.example.invalid' -d '{"username":"x","password":"x"}' "$API/v1/session"
```

- **Expect**: `{"code":"forbidden",...} 403`.
- **Failure means**: `NOINXTRACE_ALLOWED_ORIGINS` allows an origin it should not.
- **Status**: **Verified** (run).

#### V15 The session cookie has the expected attributes

```bash
login_body | curl -fsS --noproxy '*' -D - -o /dev/null -X POST -H 'Content-Type: application/json' -H "Origin: $ORIGIN" -d @- "$API/v1/session" \
  | awk 'tolower($0) ~ /^set-cookie:/ {sub(/=[^;]*/, "=<redacted>"); print; found=1} END {exit !found}'
```

Use `login_body` from 2.3 to stream the synthetic password from the hidden prompt. The header display redacts the cookie value.

- **Expect** with the 1.2 settings: `__Host-noinxtrace_session=...; HttpOnly; Max-Age=28800; Path=/; SameSite=strict; Secure` and no `Domain`. With the shipped loopback settings the name is `noinxtrace_session` and `Secure` is absent.
  A second line shows the device cookie, `__Host-noinxtrace_device`, with the same attributes and `Max-Age=7776000`.
- **Failure means**: a missing `Secure` or `__Host-` on a public host means `NOINXTRACE_COOKIE_SECURE` is `false`, which the server only allows for loopback origins.
- **Status**: **Verified** (public-host response in the original rehearsal and loopback form by config); **Proposed** (streaming wrapper).

#### V16 Cookie and CSRF are both required for a write

```sh
curl -sS --noproxy '*' -o /dev/null -w '%{http_code}\n' -b "$JAR" -X POST -H "Origin: $ORIGIN" -H 'Content-Type: application/json' -d '{}' "$API/v1/projects/$PROJECT/ingest-keys"
```

- **Expect**: `403` (no `X-CSRF-Token`).
- **Failure means**: a write is accepted with the cookie alone, so a cross-site request could change keys.
- **Status**: **Verified** (run).

#### V17 The key lifecycle works and a revoked key stops

Run the rotation and revocation of 2.3 with a synthetic batch (one span; see [Contracts](CONTRACTS.md#representation-and-validation) for the shape), then:

```sh
curl -sS --noproxy '*' -o /dev/null -w '%{http_code}\n' -X POST -H "Authorization: Bearer $OLD_KEY" -H 'Content-Type: application/json' --data-binary @"$BATCH" "$API/v1/ingest"
```

- **Expect**: `200` with the successor key and with the predecessor during its overlap; `401` for the predecessor after revocation.
- **Failure means**: a `200` after revocation means revocation is not enforced: treat every key of the project as exposed.
- **Status**: **Verified** (run).

#### V18 Check synthetic markers in request logs

```sh
nt_compose logs --since=5m api | grep -c 'SYNTHETIC-MARKER-7f3a'
nt_compose logs --since=5m dashboard | grep -c 'SYNTHETIC-MARKER-7f3a'
grep -c 'SYNTHETIC-MARKER-7f3a' /var/log/nginx/noinxtrace.access.log
grep -c 'SYNTHETIC-MARKER-7f3a' /var/log/nginx/noinxtrace.error.log
```

Send a synthetic batch whose span `name` is `SYNTHETIC-MARKER-7f3a` and include the same text in the ingest URL query. Also load a dashboard page with that marker in its query, so the check reaches the dashboard. Inspect the error log separately with restricted access. `grep -c` prints `0` and exits 1 for no matches. An unreadable or missing log gives no evidence.

- **Expect**: `0` in the API output and proxy access log for these requests. Any dashboard or nginx error log match shows that the tested path logged the marker. A zero count there only describes this sample.
- **Failure means**: a marker in the access log warrants checking the active format and any inherited logging. Treat dashboard output and nginx diagnostics as sensitive, even with `crit` (1.6).
- **Status**: **Verified** (API output in the original rehearsal); **Proposed** (Compose and proxy checks).

#### V19 The runtime role cannot change the schema or the audit trail

```sh
printf "SELECT has_schema_privilege('noinxtrace_runtime','public','CREATE');\nSELECT has_table_privilege('noinxtrace_runtime','public.spans','UPDATE');\nSELECT has_table_privilege('noinxtrace_runtime','public.ingest_keys','DELETE');\n" | dbsql
```

- **Expect**: `f`, `f`, `f`.
- **Failure means**: the grants of `container-migrate.py` or `00-roles.sh` were changed or not applied: the API could alter its own tables.
- **Status**: **Verified** (run, on the same grants through the migration function; the query through `dbsql` is **Proposed**).

#### V20 No unexpected uncertain jobs

```sh
printf 'SELECT state, count(*) FROM public.jobs GROUP BY state ORDER BY state;\n' | dbsql
```

- **Expect**: on a fresh install, no rows. Later, no `uncertain` rows you did not account for.
- **Failure means**: an `uncertain` job is a provider call whose outcome is unknown and whose reservation is held. Reconcile it with the provider's own evidence before any new spend ([Durable jobs](../apps/server/app/jobs/README.md#uncertain-outcomes-and-recovery)). This query stands in for a job-queue metric the stack does not export.
- **Status**: **Verified** (run; the query through `dbsql` is **Proposed**).

#### V21 The proxy rate-limits logins (Remote)

```sh
for i in 1 2 3 4 5 6 7 8 9 10; do curl -sS $RESOLVE -o /dev/null -w '%{http_code} ' -X POST -H 'Content-Type: application/json' -H "Origin: $PUBLIC" -d "{\"username\":\"no-such-user-$i\",\"password\":\"synthetic\"}" "$PUBLIC/v1/session"; done; echo
```

Run it once on a fresh install: the first requests use part of the shared per-address login budget of 1.4, which resets after its window.

- **Expect**: `401` for the first requests, then `429` from the proxy before the application's own limit (20) is reached.
- **Failure means**: ten `401` answers in a row mean the edge limit is not applied.
- **Status**: **Proposed** (needs the proxy).

#### V22 A backup restores in isolation

Follow 3.4 and 3.5 with the latest backup. The block of 3.4 runs this comparison itself, before reconciliation changes job states and counts, so do not repeat it afterwards:

```bash
diff <(nt_manifest) <(sed '$d' "${BACKUP_DIR:?Select the backup bundle}/manifest")
```

- **Expect**: no difference, then `/readyz` is `ready` and V08 to V19 pass on the reconciled copy.
- **Failure means**: the backup, its key or the procedure cannot be relied on. Fix that before the next upgrade.
- **Status**: **Proposed** (the database part was **Verified** by the rehearsal in 3.6; the Compose and encryption steps were not run).

#### V23 The repository checks for this guide pass

```sh
python3 -B -m unittest discover -s scripts -p 'test_hardening.py' -v
```

- **Expect**: every test passes.
- **Failure means**: the guide names something the code does not have, or a code change made a statement stale. Fix the guide or the code, not the test.
- **Status**: **Verified** (run).

## 6. Known gaps

Controls this guide would like to rely on and cannot. Each should become an issue; none is described above as available.

| Gap | Effect now |
| --- | --- |
| No job-queue series (such as the age of the oldest queued job) in the operator exposition, although the job service (NT-21) exists. | Use V20 for job state. See [Operations](OPERATIONS.md#observe-the-service). |
| No real client address for login throttling behind the dashboard hop. | Anonymous traffic can exhaust the shared address budget even with the proposed edge limit, blocking browsers that never signed in (1.4). |
| The operator listener has no private-interface wiring in Compose. | Scrape by `nt_compose exec` (V11). |
| Pepper rotation needs a permanent override because the shipped file has no pepper version. | 2.5. |
| Retention has no shipped scheduler. | Nothing expires until you schedule the [retention command](OPERATIONS.md#retention-and-deletion). Backups keep deleted data until they expire. |
| Encryption of captured content is opt-in per project, does not cover metadata and has no Compose wiring shipped. | Follow [encryption](ENCRYPTION.md). Without it, captured content is not encrypted in the database, and backups are encrypted as files only. |
| The recovery rehearsal covers the database only, not Compose, encryption, a second host or a large volume. | Sections 3 and 4.2 still need their first real run on the target host. |
| Backups, their rotation and the record of deletions and revocations are not scheduled or monitored by anything shipped. | Schedule and alert from the host (3.1, 3.3). |
| No dashboard route or screen for ingest-key administration, trace deletion, dataset writes, run submission or the model judge. | Use the loopback API from the host (2.3). |
| The evaluation runner connects as `noinxtrace_runtime`; there is no narrower role for it. | It can write sessions, ingest keys and `principals.password_hash`. Treat a runner host as sensitive as an API host. |
| The [local Compose walkthrough](LOCAL-COMPOSE.md#verified-walkthrough) covered the loopback stack. | The hardening procedures marked **Proposed** still need a run on the target host. |
