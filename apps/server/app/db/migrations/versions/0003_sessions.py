"""Store dashboard principals, memberships, session digests and login throttles."""

import sqlalchemy as sa
from alembic import op

revision = "0003_sessions"
down_revision = "0002_ingest_keys"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "principals",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("username", sa.String(64), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("disabled_at", sa.DateTime(timezone=True)),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_principals")),
        sa.UniqueConstraint("username", name=op.f("uq_principals_username")),
        sa.CheckConstraint(
            "username ~ '^[a-z0-9][a-z0-9._@+-]{2,63}$'",
            name=op.f("ck_principals_username"),
        ),
        sa.CheckConstraint(
            "password_hash LIKE '$argon2id$%' AND char_length(password_hash) <= 255",
            name=op.f("ck_principals_password_hash"),
        ),
    )
    op.create_table(
        "memberships",
        sa.Column("principal_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("role", sa.String(8), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint(
            "principal_id", "project_id", name=op.f("pk_memberships")
        ),
        sa.ForeignKeyConstraint(
            ["principal_id"],
            ["principals.id"],
            name=op.f("fk_memberships_principal_id_principals"),
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_memberships_project_id_projects"),
        ),
        sa.CheckConstraint(
            "role IN ('viewer', 'operator', 'admin')", name=op.f("ck_memberships_role")
        ),
    )
    op.create_index("ix_memberships_project_id", "memberships", ["project_id"])
    op.create_table(
        "sessions",
        sa.Column("token_digest", sa.LargeBinary(), nullable=False),
        sa.Column("principal_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.PrimaryKeyConstraint("token_digest", name=op.f("pk_sessions")),
        sa.ForeignKeyConstraint(
            ["principal_id"],
            ["principals.id"],
            name=op.f("fk_sessions_principal_id_principals"),
        ),
        sa.CheckConstraint(
            "octet_length(token_digest) = 32", name=op.f("ck_sessions_token_digest")
        ),
        sa.CheckConstraint(
            "expires_at > created_at", name=op.f("ck_sessions_expires_at")
        ),
    )
    op.create_index("ix_sessions_principal_id", "sessions", ["principal_id"])
    op.create_index("ix_sessions_expires_at", "sessions", ["expires_at"])
    op.create_table(
        "auth_throttles",
        sa.Column("key_digest", sa.LargeBinary(), nullable=False),
        sa.Column("failures", sa.Integer(), nullable=False),
        sa.Column("window_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("locked_until", sa.DateTime(timezone=True)),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("key_digest", name=op.f("pk_auth_throttles")),
        sa.CheckConstraint(
            "octet_length(key_digest) = 32", name=op.f("ck_auth_throttles_key_digest")
        ),
        sa.CheckConstraint("failures >= 0", name=op.f("ck_auth_throttles_failures")),
    )
    op.create_index("ix_auth_throttles_updated_at", "auth_throttles", ["updated_at"])


def downgrade() -> None:
    op.drop_table("auth_throttles")
    op.drop_table("sessions")
    op.drop_table("memberships")
    op.drop_table("principals")
