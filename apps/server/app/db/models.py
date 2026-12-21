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
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )

    __table_args__ = (
        sa.UniqueConstraint("project_id", "span_id"),
        sa.ForeignKeyConstraint(
            ["project_id", "trace_id"], ["traces.project_id", "traces.trace_id"]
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
        sa.CheckConstraint("operation IN ('replay', 'evaluation')", name="operation"),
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
