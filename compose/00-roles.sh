#!/usr/bin/env bash
# The upstream entrypoint supplies PGPASSWORD and the provisioning socket.
(
    set -eu
    psql -X --no-password --set=ON_ERROR_STOP=1 --username postgres --dbname noinxtrace <<'SQL'
DO $roles$
DECLARE
    owner_password text := pg_read_file('/run/secrets/owner_password');
    runtime_password text := pg_read_file('/run/secrets/runtime_password');
BEGIN
    IF owner_password !~ '^[0-9a-f]{64}$' OR runtime_password !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'Invalid role secret file';
    END IF;
    EXECUTE format('CREATE ROLE noinxtrace_owner LOGIN NOINHERIT PASSWORD %L', owner_password);
    EXECUTE format('CREATE ROLE noinxtrace_runtime LOGIN NOINHERIT PASSWORD %L', runtime_password);
    ALTER DATABASE noinxtrace OWNER TO noinxtrace_owner;
    REVOKE CONNECT ON DATABASE postgres, template1 FROM PUBLIC;
    REVOKE CONNECT, TEMPORARY ON DATABASE noinxtrace FROM PUBLIC;
    GRANT CONNECT ON DATABASE noinxtrace TO noinxtrace_runtime;
EXCEPTION WHEN OTHERS THEN
    RAISE EXCEPTION 'Could not provision database roles (SQLSTATE %)', SQLSTATE;
END;
$roles$;
SQL
)
