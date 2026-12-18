"""Store project-scoped ingest key digests and lifecycle metadata."""

import sqlalchemy as sa
from alembic import op

revision = "0002_ingest_keys"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ingest_keys",
        sa.Column("public_id", sa.String(32), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("digest", sa.LargeBinary(), nullable=False),
        sa.Column("pepper_version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("last_used_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("rotated_at", sa.DateTime(timezone=True)),
        sa.PrimaryKeyConstraint("public_id", name=op.f("pk_ingest_keys")),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_ingest_keys_project_id_projects"),
        ),
        sa.CheckConstraint(
            "public_id ~ '^[0-9a-f]{32}$'", name=op.f("ck_ingest_keys_public_id")
        ),
        sa.CheckConstraint(
            "octet_length(digest) = 32", name=op.f("ck_ingest_keys_digest")
        ),
        sa.CheckConstraint(
            "pepper_version BETWEEN 1 AND 65535",
            name=op.f("ck_ingest_keys_pepper_version"),
        ),
    )
    op.create_index("ix_ingest_keys_project_id", "ingest_keys", ["project_id"])


def downgrade() -> None:
    op.drop_table("ingest_keys")
