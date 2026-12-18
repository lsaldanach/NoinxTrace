# Persistence

[Repository map](../../../../docs/STRUCTURE.md) · [Schema history](migrations/README.md)

Use `create_database_engine()` with `NOINXTRACE_DATABASE_URL` configured as a
`postgresql+asyncpg` URL. Create one session per unit of work with
`create_session_factory(engine)`. The caller manages transactions and disposes
the engine on shutdown.

## Trace storage

Trace and span IDs are scoped to a project. A span's trace foreign key includes
both `project_id` and `trace_id`. Resolve a parent by matching the child's
`(project_id, trace_id, parent_span_id)` to the parent's
`(project_id, trace_id, span_id)`. The parent pointer has no foreign key so a
child can arrive first. A missing or cyclic link leaves the trace graph incomplete.

Span token counts preserve SQL NULL for unknown values. Trace counts and token
totals start at zero. The writer maintains the first start, counts, totals and
`updated_at` in the same transaction as new spans. Runtime grants make span rows
immutable for the application.

## Ingest keys

`ingest_keys` holds one row per key: the public ID, the project, a 32-byte
keyed digest, the pepper version and lifecycle timestamps. It never holds a
secret. See [Ingest keys](../core/README.md#ingest-keys).

## Runtime grants

Use a dedicated database and a runtime role that owns no objects and inherits
no extra privileges. Provision its login separately. As the database owner,
apply these grants after migrating, substituting the actual database and role
names for `noinxtrace` and `noinxtrace_runtime`.

```sql
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE TEMPORARY ON DATABASE noinxtrace FROM PUBLIC;
GRANT CONNECT ON DATABASE noinxtrace TO noinxtrace_runtime;
GRANT USAGE ON SCHEMA public TO noinxtrace_runtime;
GRANT SELECT, INSERT, UPDATE ON public.traces TO noinxtrace_runtime;
GRANT SELECT, INSERT ON public.spans TO noinxtrace_runtime;
GRANT SELECT, INSERT, UPDATE ON public.ingest_keys TO noinxtrace_runtime;
```

The migration owner manages the schema and project records. The runtime role
has no DDL, span update or delete privileges and cannot delete ingest keys; a
key ends by revocation or expiry. Retention will use a separate
role. The runtime grants cover both tables across all projects. The application
must authorize the project and scope every query to it.
