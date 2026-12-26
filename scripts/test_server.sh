#!/bin/sh
# Run the API and job runner tests against a disposable PostgreSQL 16 on loopback.
# Extra arguments go to pytest. TEST_DB_PORT fixes the host port; Docker picks one
# otherwise. UV names the uv command.
set -eu

root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
UV=${UV:-uv}
# The same digest as the local stack.
image=$(sed -n 's/.*"image": "\(postgres:16@sha256:[0-9a-f]\{64\}\)".*/\1/p' "$root/docker-compose.yml")
[ -n "$image" ] || { echo 'No PostgreSQL image in docker-compose.yml' >&2; exit 1; }

cd "$root/apps/server"
$UV sync --locked --no-editable --python 3.12 --extra otlp

work=$(mktemp -d)
# Docker writes the ID once the container exists, even if it then fails to start.
# Only that container is removed.
cleanup() {
    if [ -s "$work/cid" ]; then
        docker rm --force --volumes "$(cat "$work/cid")" >/dev/null ||
            echo 'Could not remove the test database container' >&2
    fi
    rm -rf "$work"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# No password: the port is bound to loopback and holds only synthetic test data.
docker run --detach --cidfile "$work/cid" \
    --name "noinxtrace-test-db-$(date +%s)-$$" \
    --publish "127.0.0.1:${TEST_DB_PORT:-}:5432" \
    --tmpfs /var/lib/postgresql/data \
    --env POSTGRES_HOST_AUTH_METHOD=trust "$image" >/dev/null
db=$(cat "$work/cid")

# The server used during initialization does not listen on TCP.
tries=0
until docker exec "$db" pg_isready -q -h 127.0.0.1 -U postgres; do
    tries=$((tries + 1))
    if [ "$tries" -ge 60 ]; then
        echo 'PostgreSQL did not become ready' >&2
        docker logs --tail 20 "$db" >&2
        exit 1
    fi
    sleep 1
done
address=$(docker port "$db" 5432/tcp)

NOINXTRACE_TEST_DATABASE_URL="postgresql+asyncpg://postgres@127.0.0.1:${address##*:}/postgres" \
    $UV run --no-sync pytest "$@"
