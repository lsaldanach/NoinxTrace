"""Drop the unique constraint on spans that repeats its primary key."""

from alembic import op

revision = "0015_drop_span_unique"
down_revision = "0014_encryption"
branch_labels = None
depends_on = None

# Fail instead of queueing behind a long transaction and blocking later queries.
_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"
_RESET_LOCK_TIMEOUT = "SET LOCAL lock_timeout TO DEFAULT"

# A foreign key depends on one of the two indexes. PostgreSQL picks the older
# one, which is the primary key unless it was rebuilt or restored later. A key
# that uses the duplicate is dropped first and added back after it, so that the
# primary key is the only candidate. Its definition is kept as the catalog has it.
_UPGRADE = """
DO $drop_duplicate$
DECLARE
    dependents jsonb;
    fk record;
BEGIN
    SELECT coalesce(jsonb_agg(jsonb_build_object(
        'owner', f.conrelid::regclass::text,
        'name', f.conname,
        'definition', pg_get_constraintdef(f.oid),
        'validated', f.convalidated
    ) ORDER BY f.oid), '[]')
    INTO dependents
    FROM pg_constraint AS f
    JOIN pg_constraint AS u ON u.conindid = f.conindid
    WHERE f.contype = 'f' AND f.confrelid = 'spans'::regclass
      AND u.conrelid = 'spans'::regclass
      AND u.conname = 'uq_spans_project_id_span_id';

    FOR fk IN SELECT * FROM jsonb_to_recordset(dependents)
        AS d(owner text, name text, definition text, validated boolean)
    LOOP
        EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', fk.owner, fk.name);
    END LOOP;

    ALTER TABLE spans DROP CONSTRAINT uq_spans_project_id_span_id;

    FOR fk IN SELECT * FROM jsonb_to_recordset(dependents)
        AS d(owner text, name text, definition text, validated boolean)
    LOOP
        -- The definition of an unvalidated key already ends in NOT VALID.
        EXECUTE format(
            'ALTER TABLE %s ADD CONSTRAINT %I %s %s', fk.owner, fk.name,
            fk.definition, CASE WHEN fk.validated THEN 'NOT VALID' ELSE '' END
        );
        IF fk.validated THEN
            EXECUTE format(
                'ALTER TABLE %s VALIDATE CONSTRAINT %I', fk.owner, fk.name
            );
        END IF;
    END LOOP;
END;
$drop_duplicate$
"""


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_UPGRADE)
    op.execute(_RESET_LOCK_TIMEOUT)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.create_unique_constraint(
        op.f("uq_spans_project_id_span_id"), "spans", ["project_id", "span_id"]
    )
    op.execute(_RESET_LOCK_TIMEOUT)
