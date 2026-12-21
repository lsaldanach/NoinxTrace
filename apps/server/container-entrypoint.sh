#!/bin/sh
set -eu

if ! password=$(cat "${NOINXTRACE_DB_PASSWORD_FILE:?database secret file required}"); then
    echo 'Cannot read database secret file' >&2
    exit 1
fi
case "$password" in
    *[!0123456789abcdef]*) echo 'Invalid database secret file' >&2; exit 1 ;;
esac
if [ "${#password}" -ne 64 ]; then
    echo 'Invalid database secret file' >&2
    exit 1
fi
export NOINXTRACE_DATABASE_URL="postgresql+asyncpg://${NOINXTRACE_DB_USER:?database role required}:$password@db/noinxtrace"
unset password
exec "$@"
