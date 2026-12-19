"""Store a comparison fingerprint of each span accepted by v1 ingestion."""

import sqlalchemy as sa
from alembic import op

revision = "0004_ingest_fingerprint"
down_revision = "0003_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Older rows lack the submitted payload and cannot be backfilled reliably.
    # Both additions can be retried if validation failed after the DDL committed.
    op.add_column(
        "spans",
        sa.Column("ingest_fingerprint", sa.LargeBinary(), nullable=True),
        if_not_exists=True,
    )
    op.execute("""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = 'spans'::regclass
                  AND conname = 'ck_spans_ingest_fingerprint'
            ) THEN
                ALTER TABLE spans ADD CONSTRAINT ck_spans_ingest_fingerprint
                    CHECK (octet_length(ingest_fingerprint) = 32) NOT VALID;
            END IF;
        END;
        $$
    """)
    # Release the ACCESS EXCLUSIVE lock before validation scans existing rows.
    with op.get_context().autocommit_block():
        op.execute("ALTER TABLE spans VALIDATE CONSTRAINT ck_spans_ingest_fingerprint")


def downgrade() -> None:
    op.drop_constraint(op.f("ck_spans_ingest_fingerprint"), "spans", type_="check")
    op.drop_column("spans", "ingest_fingerprint")
