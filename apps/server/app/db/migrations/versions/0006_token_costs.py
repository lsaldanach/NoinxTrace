"""Store effective model rates and project-scoped usage estimates."""

import sqlalchemy as sa
from alembic import op

revision = "0006_token_costs"
down_revision = "0005_jobs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "prices",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(64), nullable=False),
        sa.Column("model", sa.String(128), nullable=False),
        sa.Column("version", sa.String(64), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("input_per_million", sa.Numeric(20, 12), nullable=False),
        sa.Column("output_per_million", sa.Numeric(20, 12), nullable=False),
        sa.Column("effective_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("effective_until", sa.DateTime(timezone=True)),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_prices")),
        sa.UniqueConstraint(
            "provider",
            "model",
            "version",
            name=op.f("uq_prices_provider_model_version"),
        ),
        sa.UniqueConstraint(
            "provider",
            "model",
            "effective_from",
            name=op.f("uq_prices_provider_model_effective_from"),
        ),
        sa.CheckConstraint("currency ~ '^[A-Z]{3}$'", name=op.f("ck_prices_currency")),
        sa.CheckConstraint("version <> ''", name=op.f("ck_prices_version")),
        sa.CheckConstraint(
            "input_per_million >= 0 AND input_per_million < 100000000 AND "
            "output_per_million >= 0 AND output_per_million < 100000000",
            name=op.f("ck_prices_rates"),
        ),
        sa.CheckConstraint(
            "isfinite(effective_from) AND (effective_until IS NULL OR "
            "(isfinite(effective_until) AND effective_from < effective_until))",
            name=op.f("ck_prices_interval"),
        ),
    )
    op.create_table(
        "usage_estimates",
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("span_id", sa.Uuid(), nullable=False),
        sa.Column("price_id", sa.Uuid()),
        sa.Column("amount", sa.Numeric(38, 18)),
        sa.Column("state", sa.String(13), nullable=False),
        sa.PrimaryKeyConstraint(
            "project_id", "span_id", name=op.f("pk_usage_estimates")
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "span_id"],
            ["spans.project_id", "spans.span_id"],
            name=op.f("fk_usage_estimates_project_id_span_id_spans"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["price_id"], ["prices.id"], name=op.f("fk_usage_estimates_price_id_prices")
        ),
        sa.CheckConstraint(
            "(state = 'estimated' AND price_id IS NOT NULL AND amount IS NOT NULL "
            "AND amount >= 0 AND amount < 100000000000000000000) OR "
            "(state IN ('missing_usage', 'missing_price') AND "
            "price_id IS NULL AND amount IS NULL)",
            name=op.f("ck_usage_estimates_state"),
        ),
    )


def downgrade() -> None:
    op.drop_table("usage_estimates")
    op.drop_table("prices")
