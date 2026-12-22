from datetime import datetime
from decimal import Decimal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    metadata = sa.MetaData(
        naming_convention={
            "pk": "pk_%(table_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
        }
    )


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )
    # Opt-in to a plaintext projection of captured prompts and responses.
    search_text_enabled: Mapped[bool] = mapped_column(
        sa.Boolean, server_default=sa.text("false")
    )
    replay_enabled: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    ingest_before: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    dataset_before: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))

    # The model approved to judge this project's content. NULL keeps judging off.
    judge_model: Mapped[str | None] = mapped_column(sa.String(128))
    # NULL keeps capture values unstored; see docs/ENCRYPTION.md.
    encryption_state: Mapped[str | None] = mapped_column(sa.String(10))
    encryption_key_id: Mapped[UUID | None]

    __table_args__ = (
        sa.CheckConstraint(
            "encryption_state IN ('activating', 'active')", name="encryption_state"
        ),
        sa.CheckConstraint(
            "(encryption_state IS NULL) = (encryption_key_id IS NULL)",
            name="encryption_key",
        ),
        sa.CheckConstraint(
            "encryption_state IS NULL OR NOT search_text_enabled",
            name="encryption_search",
        ),
    )


class TraceDeletion(Base):
    __tablename__ = "trace_deletions"

    project_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("projects.id"), primary_key=True
    )
    trace_id: Mapped[UUID] = mapped_column(primary_key=True)
    marked_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    actor_id: Mapped[UUID | None]
    reason: Mapped[str] = mapped_column(sa.String(9))

    __table_args__ = (
        sa.CheckConstraint("reason IN ('request', 'expiry', 'restore')", name="reason"),
        sa.Index(
            "ix_trace_deletions_pending",
            "project_id",
            "marked_at",
            "trace_id",
            postgresql_where=sa.text("completed_at IS NULL"),
        ),
        sa.Index(
            "ix_trace_deletions_completed", "project_id", "completed_at", "trace_id"
        ),
    )


class RetentionEvent(Base):
    __tablename__ = "retention_events"

    id: Mapped[int] = mapped_column(sa.BigInteger, sa.Identity(), primary_key=True)
    project_id: Mapped[UUID] = mapped_column(sa.ForeignKey("projects.id"))
    data_class: Mapped[str] = mapped_column(sa.String(16))
    removed: Mapped[int]
    policy_version: Mapped[int] = mapped_column(server_default="1")
    age_days: Mapped[int | None]
    boundary: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    occurred_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )

    __table_args__ = (
        sa.Index("ix_retention_events_project_time", "project_id", "occurred_at", "id"),
    )


class DeletedSpan(Base):
    __tablename__ = "deleted_spans"

    project_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("projects.id"), primary_key=True
    )
    span_id: Mapped[UUID] = mapped_column(primary_key=True)
    deleted_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )

    __table_args__ = (
        sa.Index(
            "ix_deleted_spans_project_time", "project_id", "deleted_at", "span_id"
        ),
    )


class IngestKey(Base):
    __tablename__ = "ingest_keys"

    public_id: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    project_id: Mapped[UUID] = mapped_column(sa.ForeignKey("projects.id"))
    digest: Mapped[bytes] = mapped_column(sa.LargeBinary)
    pepper_version: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    rotated_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))

    __table_args__ = (
        sa.CheckConstraint("public_id ~ '^[0-9a-f]{32}$'", name="public_id"),
        sa.CheckConstraint("octet_length(digest) = 32", name="digest"),
        sa.CheckConstraint("pepper_version BETWEEN 1 AND 65535", name="pepper_version"),
        sa.Index("ix_ingest_keys_project_id", project_id),
    )


ingest_quota_buckets = sa.Table(
    "ingest_quota_buckets",
    Base.metadata,
    sa.Column(
        "project_id",
        sa.Uuid(),
        sa.ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    ),
    sa.Column(
        "key_id",
        sa.String(32),
        sa.ForeignKey("ingest_keys.public_id", ondelete="CASCADE"),
    ),
    sa.Column("units", sa.BigInteger, nullable=False),
    sa.Column("refilled_at", sa.DateTime(timezone=True), nullable=False),
    sa.UniqueConstraint("project_id", "key_id", postgresql_nulls_not_distinct=True),
    sa.CheckConstraint("units >= 0", name="units"),
    sa.Index("ix_ingest_quota_buckets_key", "key_id"),
)


class Principal(Base):
    __tablename__ = "principals"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(sa.String(64), unique=True)
    password_hash: Mapped[str] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    disabled_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))

    __table_args__ = (
        sa.CheckConstraint(
            "username ~ '^[a-z0-9][a-z0-9._@+-]{2,63}$'", name="username"
        ),
        sa.CheckConstraint(
            "password_hash LIKE '$argon2id$%' AND char_length(password_hash) <= 255",
            name="password_hash",
        ),
    )


class Membership(Base):
    __tablename__ = "memberships"

    principal_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("principals.id"), primary_key=True
    )
    project_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("projects.id"), primary_key=True
    )
    role: Mapped[str] = mapped_column(sa.String(8))
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))

    __table_args__ = (
        sa.CheckConstraint("role IN ('viewer', 'operator', 'admin')", name="role"),
        sa.Index("ix_memberships_project_id", project_id),
    )


class BrowserSession(Base):
    __tablename__ = "sessions"

    token_digest: Mapped[bytes] = mapped_column(sa.LargeBinary, primary_key=True)
    principal_id: Mapped[UUID] = mapped_column(sa.ForeignKey("principals.id"))
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))

    __table_args__ = (
        sa.CheckConstraint("octet_length(token_digest) = 32", name="token_digest"),
        sa.CheckConstraint("expires_at > created_at", name="expires_at"),
        sa.Index("ix_sessions_principal_id", principal_id),
        sa.Index("ix_sessions_expires_at", expires_at),
    )


class AuthThrottle(Base):
    __tablename__ = "auth_throttles"

    key_digest: Mapped[bytes] = mapped_column(sa.LargeBinary, primary_key=True)
    failures: Mapped[int]
    window_started_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    locked_until: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))

    __table_args__ = (
        sa.CheckConstraint("octet_length(key_digest) = 32", name="key_digest"),
        sa.CheckConstraint("failures >= 0", name="failures"),
        sa.Index("ix_auth_throttles_updated_at", updated_at),
    )


class Trace(Base):
    __tablename__ = "traces"

    project_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("projects.id"), primary_key=True
    )
    trace_id: Mapped[UUID] = mapped_column(primary_key=True)
    started_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    span_count: Mapped[int] = mapped_column(sa.BigInteger, server_default="0")
    error_count: Mapped[int] = mapped_column(sa.BigInteger, server_default="0")
    input_tokens: Mapped[int] = mapped_column(sa.BigInteger, server_default="0")
    output_tokens: Mapped[int] = mapped_column(sa.BigInteger, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )

    __table_args__ = (
        sa.CheckConstraint("span_count >= 0", name="span_count"),
        sa.CheckConstraint("error_count >= 0", name="error_count"),
        sa.CheckConstraint("input_tokens >= 0", name="input_tokens"),
        sa.CheckConstraint("output_tokens >= 0", name="output_tokens"),
        sa.Index(
            "ix_traces_project_time", project_id, started_at.desc(), trace_id.desc()
        ),
    )


class Span(Base):
    __tablename__ = "spans"

    project_id: Mapped[UUID] = mapped_column(primary_key=True)
    span_id: Mapped[UUID] = mapped_column(primary_key=True)
    trace_id: Mapped[UUID]
    parent_span_id: Mapped[UUID | None]
    name: Mapped[str] = mapped_column(sa.String(128))
    kind: Mapped[str] = mapped_column(sa.String(9))
    status: Mapped[str] = mapped_column(sa.String(9))
    started_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    duration_ns: Mapped[int] = mapped_column(sa.BigInteger)
    provider: Mapped[str | None] = mapped_column(sa.String(64))
    model: Mapped[str | None] = mapped_column(sa.String(128))
    input_tokens: Mapped[int | None]
    output_tokens: Mapped[int | None]
    attributes: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    events: Mapped[list | None] = mapped_column(JSONB(none_as_null=True))
    input: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    output: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    error: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    capture_policy_version: Mapped[int]
    ingest_fingerprint: Mapped[bytes | None] = mapped_column(sa.LargeBinary)
    # Ciphertext lives apart from the plaintext columns, never inside them.
    input_sealed: Mapped[bytes | None] = mapped_column(sa.LargeBinary)
    input_key_id: Mapped[UUID | None]
    output_sealed: Mapped[bytes | None] = mapped_column(sa.LargeBinary)
    output_key_id: Mapped[UUID | None]
    fingerprint_keyed: Mapped[bool] = mapped_column(
        sa.Boolean, server_default=sa.false()
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )

    __table_args__ = (
        sa.UniqueConstraint("project_id", "span_id"),
        sa.ForeignKeyConstraint(
            ["project_id", "trace_id"], ["traces.project_id", "traces.trace_id"]
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "input_key_id"],
            ["project_keys.project_id", "project_keys.id"],
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "output_key_id"],
            ["project_keys.project_id", "project_keys.id"],
        ),
        sa.CheckConstraint(
            "(input_sealed IS NULL AND input_key_id IS NULL) OR "
            "(input_sealed IS NOT NULL AND input_key_id IS NOT NULL "
            "AND input IS NOT NULL AND input - 'state' = '{}'::jsonb)",
            name="input_sealed",
        ),
        sa.CheckConstraint(
            "(output_sealed IS NULL AND output_key_id IS NULL) OR "
            "(output_sealed IS NOT NULL AND output_key_id IS NOT NULL "
            "AND output IS NOT NULL AND output - 'state' = '{}'::jsonb)",
            name="output_sealed",
        ),
        sa.CheckConstraint(
            "parent_span_id IS NULL OR parent_span_id <> span_id", name="parent"
        ),
        sa.CheckConstraint("char_length(name) BETWEEN 1 AND 128", name="name"),
        sa.CheckConstraint(
            "kind IN ('agent', 'model', 'tool', 'retrieval', 'custom')", name="kind"
        ),
        sa.CheckConstraint(
            "status IN ('success', 'error', 'cancelled')", name="status"
        ),
        sa.CheckConstraint(
            "started_at >= TIMESTAMPTZ '2000-01-01 00:00:00+00' AND "
            "started_at < TIMESTAMPTZ '2100-01-01 00:00:00+00'",
            name="started_at",
        ),
        sa.CheckConstraint(
            "duration_ns BETWEEN 0 AND 86400000000000", name="duration_ns"
        ),
        sa.CheckConstraint("input_tokens >= 0", name="input_tokens"),
        sa.CheckConstraint("output_tokens >= 0", name="output_tokens"),
        sa.CheckConstraint("jsonb_typeof(attributes) = 'object'", name="attributes"),
        sa.CheckConstraint("jsonb_typeof(events) = 'array'", name="events"),
        sa.CheckConstraint("jsonb_typeof(input) = 'object'", name="input"),
        sa.CheckConstraint("jsonb_typeof(output) = 'object'", name="output"),
        sa.CheckConstraint("jsonb_typeof(error) = 'object'", name="error"),
        sa.CheckConstraint(
            "octet_length(ingest_fingerprint) = 32", name="ingest_fingerprint"
        ),
        sa.CheckConstraint(
            "capture_policy_version BETWEEN 1 AND 65535", name="capture_policy_version"
        ),
        sa.Index(
            "ix_spans_project_time", project_id, started_at.desc(), span_id.desc()
        ),
        sa.Index(
            "ix_spans_project_trace_time",
            "project_id",
            "trace_id",
            "started_at",
            "span_id",
        ),
        sa.Index(
            "ix_spans_project_trace_parent", "project_id", "trace_id", "parent_span_id"
        ),
    )


class SpanSearchText(Base):
    """Permitted text of one span field, kept only for projects that opted in.

    Rows hold captured, unmasked text and nothing else. They are written with the
    span, removed with it and purged when the project turns search off.
    """

    __tablename__ = "span_search_text"

    project_id: Mapped[UUID] = mapped_column(primary_key=True)
    span_id: Mapped[UUID] = mapped_column(primary_key=True)
    field: Mapped[str] = mapped_column(sa.String(6), primary_key=True)
    trace_id: Mapped[UUID]
    started_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    body: Mapped[str] = mapped_column(sa.Text)
    document: Mapped[str] = mapped_column(
        TSVECTOR, sa.Computed("to_tsvector('simple'::regconfig, body)", persisted=True)
    )

    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["project_id", "span_id"],
            ["spans.project_id", "spans.span_id"],
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("field IN ('input', 'output')", name="field"),
        sa.CheckConstraint("char_length(body) BETWEEN 1 AND 16384", name="body"),
        sa.Index("ix_span_search_text_document", document, postgresql_using="gin"),
        sa.Index(
            "ix_span_search_text_project_time",
            project_id,
            started_at.desc(),
            span_id.desc(),
        ),
    )


class Dataset(Base):
    __tablename__ = "datasets"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    project_id: Mapped[UUID] = mapped_column(sa.ForeignKey("projects.id"))
    name: Mapped[str] = mapped_column(sa.String(128))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )

    __table_args__ = (
        sa.UniqueConstraint("project_id", "id"),
        sa.CheckConstraint("char_length(name) > 0", name="name"),
    )


class DatasetRevision(Base):
    __tablename__ = "dataset_revisions"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    project_id: Mapped[UUID]
    dataset_id: Mapped[UUID]
    version: Mapped[int]
    case_count: Mapped[int]
    publication_xid: Mapped[int] = mapped_column(
        sa.BigInteger, server_default=sa.text("txid_current()")
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )

    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["project_id", "dataset_id"], ["datasets.project_id", "datasets.id"]
        ),
        sa.UniqueConstraint("dataset_id", "version"),
        sa.UniqueConstraint("project_id", "id", "case_count"),
        sa.CheckConstraint("version > 0", name="version"),
        sa.CheckConstraint("case_count BETWEEN 1 AND 50", name="case_count"),
        sa.Index(
            "ix_dataset_revisions_project_created", "project_id", "created_at", "id"
        ),
    )


class DatasetCase(Base):
    __tablename__ = "dataset_cases"

    project_id: Mapped[UUID]
    revision_id: Mapped[UUID] = mapped_column(primary_key=True)
    position: Mapped[int] = mapped_column(primary_key=True)
    case_count: Mapped[int]
    provenance: Mapped[str] = mapped_column(sa.String(9))
    input: Mapped[object | None] = mapped_column(JSONB(none_as_null=True))
    expected_output: Mapped[object | None] = mapped_column(JSONB(none_as_null=True))
    source_trace_id: Mapped[UUID | None]
    source_span_id: Mapped[UUID | None]

    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["project_id", "revision_id", "case_count"],
            [
                "dataset_revisions.project_id",
                "dataset_revisions.id",
                "dataset_revisions.case_count",
            ],
        ),
        sa.UniqueConstraint("project_id", "revision_id", "position", "source_span_id"),
        sa.Index(
            "ix_dataset_cases_source_trace",
            "project_id",
            "source_trace_id",
            "revision_id",
        ),
        sa.CheckConstraint("position BETWEEN 1 AND case_count", name="position"),
        sa.CheckConstraint(
            "(provenance = 'synthetic' AND input IS NOT NULL AND expected_output IS NOT NULL "
            "AND source_trace_id IS NULL AND source_span_id IS NULL) OR "
            "(provenance = 'capture' AND input IS NULL AND expected_output IS NULL "
            "AND source_trace_id IS NOT NULL AND source_span_id IS NOT NULL)",
            name="provenance",
        ),
    )


class DatasetCaptureContent(Base):
    __tablename__ = "dataset_capture_content"

    project_id: Mapped[UUID]
    revision_id: Mapped[UUID] = mapped_column(primary_key=True)
    position: Mapped[int] = mapped_column(primary_key=True)
    source_span_id: Mapped[UUID]
    input_field: Mapped[str] = mapped_column(sa.String(6), server_default="input")
    output_field: Mapped[str] = mapped_column(sa.String(6), server_default="output")
    input: Mapped[str] = mapped_column(sa.Text)
    expected_output: Mapped[str] = mapped_column(sa.Text)

    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["project_id", "revision_id", "position", "source_span_id"],
            [
                "dataset_cases.project_id",
                "dataset_cases.revision_id",
                "dataset_cases.position",
                "dataset_cases.source_span_id",
            ],
            name="fk_dataset_capture_content_case",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "source_span_id", "input_field"],
            [
                "span_search_text.project_id",
                "span_search_text.span_id",
                "span_search_text.field",
            ],
            name="fk_dataset_capture_content_input",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "source_span_id", "output_field"],
            [
                "span_search_text.project_id",
                "span_search_text.span_id",
                "span_search_text.field",
            ],
            name="fk_dataset_capture_content_output",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "input_field = 'input' AND output_field = 'output'", name="fields"
        ),
        sa.Index("ix_dataset_capture_content_source", "project_id", "source_span_id"),
    )


class Price(Base):
    __tablename__ = "prices"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(sa.String(64))
    model: Mapped[str] = mapped_column(sa.String(128))
    version: Mapped[str] = mapped_column(sa.String(64))
    currency: Mapped[str] = mapped_column(sa.String(3))
    input_per_million: Mapped[Decimal] = mapped_column(sa.Numeric(20, 12))
    output_per_million: Mapped[Decimal] = mapped_column(sa.Numeric(20, 12))
    effective_from: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    effective_until: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))

    __table_args__ = (
        sa.UniqueConstraint("provider", "model", "version"),
        sa.UniqueConstraint("provider", "model", "effective_from"),
        sa.CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency"),
        sa.CheckConstraint("version <> ''", name="version"),
        sa.CheckConstraint(
            "input_per_million >= 0 AND input_per_million < 100000000 AND "
            "output_per_million >= 0 AND output_per_million < 100000000",
            name="rates",
        ),
        sa.CheckConstraint(
            "isfinite(effective_from) AND (effective_until IS NULL OR "
            "(isfinite(effective_until) AND effective_from < effective_until))",
            name="interval",
        ),
    )


class UsageEstimate(Base):
    __tablename__ = "usage_estimates"

    project_id: Mapped[UUID] = mapped_column(primary_key=True)
    span_id: Mapped[UUID] = mapped_column(primary_key=True)
    price_id: Mapped[UUID | None] = mapped_column(sa.ForeignKey("prices.id"))
    amount: Mapped[Decimal | None] = mapped_column(sa.Numeric(38, 18))
    state: Mapped[str] = mapped_column(sa.String(13))

    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["project_id", "span_id"],
            ["spans.project_id", "spans.span_id"],
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "(state = 'estimated' AND price_id IS NOT NULL AND amount IS NOT NULL "
            "AND amount >= 0 AND amount < 100000000000000000000) OR "
            "(state IN ('missing_usage', 'missing_price') AND "
            "price_id IS NULL AND amount IS NULL)",
            name="state",
        ),
    )


class ProjectJobBudget(Base):
    __tablename__ = "project_job_budgets"

    project_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("projects.id"), primary_key=True
    )
    currency: Mapped[str] = mapped_column(sa.String(3))
    limit_units: Mapped[int] = mapped_column(sa.BigInteger)
    held_units: Mapped[int] = mapped_column(sa.BigInteger, server_default="0")
    spent_units: Mapped[int] = mapped_column(sa.BigInteger, server_default="0")

    __table_args__ = (
        sa.UniqueConstraint("project_id", "currency"),
        sa.CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency"),
        sa.CheckConstraint(
            "limit_units >= 0 AND held_units >= 0 AND spent_units >= 0 AND "
            "spent_units::numeric + held_units <= limit_units",
            name="ceiling",
        ),
    )


class Job(Base):
    __tablename__ = "jobs"

    project_id: Mapped[UUID] = mapped_column(primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    actor_id: Mapped[UUID] = mapped_column(sa.ForeignKey("principals.id"))
    operation: Mapped[str] = mapped_column(sa.String(10))
    source_id: Mapped[UUID]
    grant_id: Mapped[UUID]
    idempotency_digest: Mapped[bytes] = mapped_column(sa.LargeBinary)
    request_digest: Mapped[bytes] = mapped_column(sa.LargeBinary)
    currency: Mapped[str] = mapped_column(sa.String(3))
    ceiling_units: Mapped[int] = mapped_column(sa.BigInteger)
    actual_units: Mapped[int | None] = mapped_column(sa.BigInteger)
    state: Mapped[str] = mapped_column(sa.String(11))
    lease_version: Mapped[int] = mapped_column(sa.BigInteger)
    lease_until: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    dispatched_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    result_id: Mapped[UUID | None]
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))

    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["project_id", "currency"],
            ["project_job_budgets.project_id", "project_job_budgets.currency"],
        ),
        sa.UniqueConstraint(
            "project_id", "actor_id", "operation", "idempotency_digest"
        ),
        sa.Index(
            "ix_jobs_unfinished",
            "operation",
            "project_id",
            postgresql_where=sa.text("state IN ('queued', 'leased', 'dispatching')"),
        ),
        sa.CheckConstraint(
            "operation IN ('replay', 'evaluation', 'judge')", name="operation"
        ),
        sa.CheckConstraint(
            "octet_length(idempotency_digest) = 32 AND octet_length(request_digest) = 32",
            name="digests",
        ),
        sa.CheckConstraint(
            "ceiling_units >= 0 AND actual_units BETWEEN 0 AND ceiling_units",
            name="reservation",
        ),
        sa.CheckConstraint(
            "state IN ('queued', 'leased', 'dispatching', 'uncertain', "
            "'succeeded', 'failed', 'cancelled')",
            name="state",
        ),
        sa.CheckConstraint(
            "lease_version >= 0 AND "
            "((state IN ('leased', 'dispatching')) = (lease_until IS NOT NULL))",
            name="lease",
        ),
        sa.CheckConstraint(
            "(state NOT IN ('dispatching', 'uncertain') OR dispatched_at IS NOT NULL) AND "
            "(state NOT IN ('queued', 'leased', 'cancelled') OR dispatched_at IS NULL)",
            name="dispatch",
        ),
        sa.CheckConstraint(
            "((state IN ('succeeded', 'failed', 'cancelled')) = (actual_units IS NOT NULL)) AND "
            "(result_id IS NULL OR state = 'succeeded')",
            name="settlement",
        ),
        sa.Index(
            "ix_jobs_queued",
            project_id,
            created_at,
            id,
            postgresql_where=sa.text("state = 'queued'"),
        ),
        sa.Index(
            "ix_jobs_active_lease",
            project_id,
            state,
            lease_until,
            id,
            postgresql_where=sa.text("lease_until IS NOT NULL"),
        ),
        sa.Index(
            "ix_jobs_evaluation_run",
            "project_id",
            "grant_id",
            postgresql_where=sa.text("operation = 'evaluation'"),
        ),
        sa.Index(
            "ix_jobs_replay_source",
            "project_id",
            "source_id",
            "id",
            postgresql_where=sa.text("operation = 'replay'"),
        ),
        sa.Index(
            "ix_jobs_judge_source",
            "project_id",
            "source_id",
            "id",
            postgresql_where=sa.text("operation = 'judge'"),
        ),
        sa.Index(
            "ix_jobs_terminal_created",
            "project_id",
            "created_at",
            "id",
            postgresql_where=sa.text("state IN ('succeeded', 'failed', 'cancelled')"),
        ),
    )


class ReplayResult(Base):
    __tablename__ = "replay_results"

    project_id: Mapped[UUID] = mapped_column(primary_key=True)
    job_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_span_id: Mapped[UUID]
    source_trace_id: Mapped[UUID]
    source_field: Mapped[str] = mapped_column(sa.String(6), server_default="input")
    price_id: Mapped[UUID] = mapped_column(sa.ForeignKey("prices.id"))
    input_tokens: Mapped[int]
    output_tokens: Mapped[int]
    prompt: Mapped[str] = mapped_column(sa.Text)
    output: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )

    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["project_id", "job_id"], ["jobs.project_id", "jobs.id"]
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "source_span_id", "source_field"],
            [
                "span_search_text.project_id",
                "span_search_text.span_id",
                "span_search_text.field",
            ],
            name="fk_replay_results_source",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("source_field = 'input'", name="source_field"),
        sa.CheckConstraint("octet_length(prompt) BETWEEN 1 AND 4096", name="prompt"),
        sa.CheckConstraint("octet_length(output) BETWEEN 1 AND 16384", name="output"),
        sa.CheckConstraint(
            "input_tokens BETWEEN 0 AND 4352 AND output_tokens BETWEEN 0 AND 512",
            name="tokens",
        ),
        sa.Index("ix_replay_results_source", "project_id", "source_span_id"),
    )


class EvalRun(Base):
    """A frozen regression run: revision, candidate digest, evaluators, baseline."""

    __tablename__ = "eval_runs"

    project_id: Mapped[UUID] = mapped_column(primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    revision_id: Mapped[UUID]
    case_count: Mapped[int]
    actor_id: Mapped[UUID] = mapped_column(sa.ForeignKey("principals.id"))
    label: Mapped[str] = mapped_column(sa.String(64))
    engine_version: Mapped[int]
    evaluators: Mapped[list] = mapped_column(JSONB)
    evaluator_digest: Mapped[bytes] = mapped_column(sa.LargeBinary)
    candidate_digest: Mapped[bytes] = mapped_column(sa.LargeBinary)
    min_pass_bp: Mapped[int]
    max_regressions: Mapped[int]
    baseline_run_id: Mapped[UUID | None]
    publication_xid: Mapped[int] = mapped_column(
        sa.BigInteger, server_default=sa.text("txid_current()")
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )

    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["project_id", "revision_id", "case_count"],
            [
                "dataset_revisions.project_id",
                "dataset_revisions.id",
                "dataset_revisions.case_count",
            ],
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "baseline_run_id", "revision_id", "evaluator_digest"],
            [
                "eval_runs.project_id",
                "eval_runs.id",
                "eval_runs.revision_id",
                "eval_runs.evaluator_digest",
            ],
            name="fk_eval_runs_baseline",
        ),
        sa.UniqueConstraint("project_id", "id", "case_count"),
        sa.UniqueConstraint("project_id", "id", "revision_id", "evaluator_digest"),
        sa.CheckConstraint("char_length(label) BETWEEN 1 AND 64", name="label"),
        sa.CheckConstraint("engine_version >= 1", name="engine_version"),
        sa.CheckConstraint(
            "jsonb_typeof(evaluators) = 'array' AND "
            "jsonb_array_length(evaluators) BETWEEN 1 AND 3",
            name="evaluators",
        ),
        sa.CheckConstraint(
            "octet_length(evaluator_digest) = 32 AND octet_length(candidate_digest) = 32",
            name="digests",
        ),
        sa.CheckConstraint("min_pass_bp BETWEEN 0 AND 10000", name="min_pass_bp"),
        sa.CheckConstraint("max_regressions BETWEEN 0 AND 50", name="max_regressions"),
        sa.CheckConstraint(
            "baseline_run_id IS NULL OR baseline_run_id <> id", name="baseline"
        ),
        sa.Index("ix_eval_runs_project_created", "project_id", "created_at", "id"),
        sa.Index("ix_eval_runs_revision", "project_id", "revision_id", "id"),
        sa.Index("ix_eval_runs_baseline", "project_id", "baseline_run_id"),
    )


class EvalRunOutput(Base):
    """Temporary candidate output, subject to settlement and capture retention."""

    __tablename__ = "eval_run_outputs"

    project_id: Mapped[UUID] = mapped_column(primary_key=True)
    run_id: Mapped[UUID] = mapped_column(primary_key=True)
    position: Mapped[int] = mapped_column(primary_key=True)
    capture_revision_id: Mapped[UUID | None]
    output: Mapped[object] = mapped_column(JSONB(none_as_null=True))

    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["project_id", "run_id"], ["eval_runs.project_id", "eval_runs.id"]
        ),
        sa.ForeignKeyConstraint(
            ["capture_revision_id", "position"],
            ["dataset_capture_content.revision_id", "dataset_capture_content.position"],
            name="fk_eval_run_outputs_capture",
            ondelete="CASCADE",
        ),
        sa.Index(
            "ix_eval_run_outputs_capture",
            "capture_revision_id",
            "position",
            postgresql_where=sa.text("capture_revision_id IS NOT NULL"),
        ),
        sa.CheckConstraint("position BETWEEN 1 AND 50", name="position"),
        sa.CheckConstraint("octet_length(output::text) <= 262144", name="output"),
    )


class EvalResult(Base):
    """One evaluator verdict for one case. Skipped cases keep their rows."""

    __tablename__ = "eval_results"

    project_id: Mapped[UUID] = mapped_column(primary_key=True)
    run_id: Mapped[UUID] = mapped_column(primary_key=True)
    position: Mapped[int] = mapped_column(primary_key=True)
    evaluator_index: Mapped[int] = mapped_column(sa.SmallInteger, primary_key=True)
    kind: Mapped[str] = mapped_column(sa.String(13))
    version: Mapped[int]
    status: Mapped[str] = mapped_column(sa.String(7))
    code: Mapped[str | None] = mapped_column(sa.String(24))

    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["project_id", "run_id"], ["eval_runs.project_id", "eval_runs.id"]
        ),
        sa.CheckConstraint("position BETWEEN 1 AND 50", name="position"),
        sa.CheckConstraint("evaluator_index BETWEEN 0 AND 2", name="evaluator_index"),
        sa.CheckConstraint("version >= 1", name="version"),
        sa.CheckConstraint(
            "kind IN ('exact_match', 'json_validity', 'bounded_regex')", name="kind"
        ),
        sa.CheckConstraint(
            "status IN ('pass', 'fail', 'error', 'skipped')", name="status"
        ),
        sa.CheckConstraint(
            "(status = 'pass' AND code IS NULL) OR "
            "(status = 'fail' AND (code IS NULL OR code = 'invalid_json')) OR "
            "(status IN ('error', 'skipped') AND code IS NOT NULL)",
            name="code",
        ),
    )


class EvalSummary(Base):
    """The run's verdict, written once with its complete result set."""

    __tablename__ = "eval_summaries"

    project_id: Mapped[UUID] = mapped_column(primary_key=True)
    run_id: Mapped[UUID] = mapped_column(primary_key=True)
    case_count: Mapped[int]
    outcome: Mapped[str] = mapped_column(sa.String(9))
    pass_count: Mapped[int]
    fail_count: Mapped[int]
    error_count: Mapped[int]
    skipped_count: Mapped[int]
    regressed_count: Mapped[int]
    reasons: Mapped[list] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )

    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["project_id", "run_id", "case_count"],
            ["eval_runs.project_id", "eval_runs.id", "eval_runs.case_count"],
        ),
        sa.CheckConstraint("outcome IN ('passed', 'regressed')", name="outcome"),
        sa.CheckConstraint(
            "pass_count >= 0 AND fail_count >= 0 AND error_count >= 0 AND "
            "skipped_count >= 0 AND regressed_count >= 0 AND "
            "pass_count + fail_count + error_count + skipped_count = case_count AND "
            "regressed_count <= case_count",
            name="counts",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(reasons) = 'array' AND jsonb_array_length(reasons) <= 4 AND "
            "((outcome = 'passed') = (jsonb_array_length(reasons) = 0))",
            name="reasons",
        ),
    )


class EvalJudgement(Base):
    """One advisory model verdict on one case of a completed regression run.

    It holds no content and no release decision reads it.
    """

    __tablename__ = "eval_judgements"

    project_id: Mapped[UUID] = mapped_column(primary_key=True)
    job_id: Mapped[UUID] = mapped_column(primary_key=True)
    run_id: Mapped[UUID]
    position: Mapped[int]
    rubric_version: Mapped[int]
    judge_version: Mapped[int]
    provider: Mapped[str] = mapped_column(sa.String(64))
    model: Mapped[str] = mapped_column(sa.String(128))
    price_id: Mapped[UUID] = mapped_column(sa.ForeignKey("prices.id"))
    input_tokens: Mapped[int]
    output_tokens: Mapped[int]
    verdict: Mapped[str] = mapped_column(sa.String(6))
    score: Mapped[int] = mapped_column(sa.SmallInteger)
    uncertainty: Mapped[str] = mapped_column(sa.String(6))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )

    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["project_id", "job_id"], ["jobs.project_id", "jobs.id"]
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "run_id"], ["eval_runs.project_id", "eval_runs.id"]
        ),
        sa.CheckConstraint("position BETWEEN 1 AND 50", name="position"),
        sa.CheckConstraint(
            "rubric_version >= 1 AND judge_version >= 1", name="versions"
        ),
        sa.CheckConstraint("input_tokens >= 0 AND output_tokens >= 0", name="tokens"),
        sa.CheckConstraint("verdict IN ('pass', 'fail', 'unsure')", name="verdict"),
        sa.CheckConstraint("score BETWEEN 1 AND 5", name="score"),
        sa.CheckConstraint(
            "uncertainty IN ('low', 'medium', 'high')", name="uncertainty"
        ),
        sa.Index("ix_eval_judgements_run", "project_id", "run_id"),
    )


class ProjectKey(Base):
    """A project key wrapped by an operator key that the database never holds."""

    __tablename__ = "project_keys"

    project_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("projects.id"), primary_key=True
    )
    id: Mapped[UUID] = mapped_column(primary_key=True)
    purpose: Mapped[str] = mapped_column(sa.String(11))
    kek_id: Mapped[str] = mapped_column(sa.String(32))
    nonce: Mapped[bytes] = mapped_column(sa.LargeBinary)
    wrapped: Mapped[bytes] = mapped_column(sa.LargeBinary)
    uses: Mapped[int] = mapped_column(sa.BigInteger, server_default=sa.text("0"))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )

    __table_args__ = (
        sa.CheckConstraint("purpose IN ('data', 'fingerprint')", name="purpose"),
        sa.CheckConstraint("octet_length(nonce) = 12", name="nonce"),
        sa.CheckConstraint("octet_length(wrapped) = 48", name="wrapped"),
        sa.CheckConstraint("uses >= 0", name="uses"),
    )
