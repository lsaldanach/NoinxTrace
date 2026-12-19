"""Store a comparison fingerprint of each span accepted by v1 ingestion."""

import sqlalchemy as sa
from alembic import op

revision = "0004_ingest_fingerprint"
down_revision = "0003_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Older rows lack the submitted payload and cannot be backfilled reliably.
    op.add_column(
        "spans", sa.Column("ingest_fingerprint", sa.LargeBinary(), nullable=True)
    )
    op.create_check_constraint(
        op.f("ck_spans_ingest_fingerprint"),
        "spans",
        "octet_length(ingest_fingerprint) = 32",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_spans_ingest_fingerprint"), "spans", type_="check")
    op.drop_column("spans", "ingest_fingerprint")
