"""Seal captured values under per-project keys wrapped by an operator key."""

import sqlalchemy as sa
from alembic import op

revision = "0014_encryption"
down_revision = "0013_judge"
branch_labels = None
depends_on = None

_COLUMNS = ("input", "output")


def upgrade() -> None:
    op.create_table(
        "project_keys",
        sa.Column(
            "project_id", sa.Uuid(), sa.ForeignKey("projects.id"), primary_key=True
        ),
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("purpose", sa.String(11), nullable=False),
        sa.Column("kek_id", sa.String(32), nullable=False),
        sa.Column("nonce", sa.LargeBinary(), nullable=False),
        sa.Column("wrapped", sa.LargeBinary(), nullable=False),
        sa.Column("uses", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("purpose IN ('data', 'fingerprint')", name="purpose"),
        sa.CheckConstraint("octet_length(nonce) = 12", name="nonce"),
        sa.CheckConstraint("octet_length(wrapped) = 48", name="wrapped"),
        sa.CheckConstraint("uses >= 0", name="uses"),
    )
    # The runtime may advance the use counter, so it must not be able to reset it.
    op.execute("""
        CREATE FUNCTION public.check_project_key_uses() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        BEGIN
            IF NEW.uses < OLD.uses THEN
                RAISE EXCEPTION 'key use count cannot decrease' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
        """)
    op.execute("REVOKE EXECUTE ON FUNCTION public.check_project_key_uses() FROM PUBLIC")
    op.execute("""
        CREATE TRIGGER check_project_key_uses
        BEFORE UPDATE OF uses ON project_keys
        FOR EACH ROW EXECUTE FUNCTION public.check_project_key_uses()
        """)
    op.add_column("projects", sa.Column("encryption_state", sa.String(10)))
    op.add_column("projects", sa.Column("encryption_key_id", sa.Uuid()))
    op.create_check_constraint(
        op.f("ck_projects_encryption_state"),
        "projects",
        "encryption_state IN ('activating', 'active')",
    )
    op.create_check_constraint(
        op.f("ck_projects_encryption_key"),
        "projects",
        "(encryption_state IS NULL) = (encryption_key_id IS NULL)",
    )
    # An encrypted project can never have a plaintext search projection.
    op.create_check_constraint(
        op.f("ck_projects_encryption_search"),
        "projects",
        "encryption_state IS NULL OR NOT search_text_enabled",
    )
    for column in _COLUMNS:
        op.add_column("spans", sa.Column(f"{column}_sealed", sa.LargeBinary()))
        op.add_column("spans", sa.Column(f"{column}_key_id", sa.Uuid()))
        op.create_foreign_key(
            op.f(f"fk_spans_project_id_{column}_key_id_project_keys"),
            "spans",
            "project_keys",
            ["project_id", f"{column}_key_id"],
            ["project_id", "id"],
        )
        op.create_check_constraint(
            op.f(f"ck_spans_{column}_sealed"),
            "spans",
            f"({column}_sealed IS NULL AND {column}_key_id IS NULL) OR "
            f"({column}_sealed IS NOT NULL AND {column}_key_id IS NOT NULL "
            f"AND {column} IS NOT NULL AND {column} - 'state' = '{{}}'::jsonb)",
        )
    op.add_column(
        "spans",
        sa.Column(
            "fingerprint_keyed",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    # Dropping keys or sealed values would destroy data beyond recovery.
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM project_keys)")):
        raise RuntimeError("Encrypted projects exist; this downgrade is refused")
    op.drop_column("spans", "fingerprint_keyed")
    for column in _COLUMNS:
        op.drop_constraint(op.f(f"ck_spans_{column}_sealed"), "spans", type_="check")
        op.drop_constraint(
            op.f(f"fk_spans_project_id_{column}_key_id_project_keys"),
            "spans",
            type_="foreignkey",
        )
        op.drop_column("spans", f"{column}_key_id")
        op.drop_column("spans", f"{column}_sealed")
    for name in ("encryption_search", "encryption_key", "encryption_state"):
        op.drop_constraint(op.f(f"ck_projects_{name}"), "projects", type_="check")
    op.drop_column("projects", "encryption_key_id")
    op.drop_column("projects", "encryption_state")
    op.drop_table("project_keys")
    op.execute("DROP FUNCTION public.check_project_key_uses()")
