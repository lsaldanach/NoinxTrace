"""The table layouts. Columns follow the merged ``spans`` model.

Left out on purpose, equally for all three: the traces table and its foreign
key, check constraints and row values that only encryption fills.
"""

from datetime import timedelta

from benchmarks.partitioning import generator

# current: the schema as of 0014_encryption. current_no_uq: the same without the
# duplicate unique index, which 0015_drop_span_unique removed. brin: variant A. range: variant B.
VARIANTS = ("current", "current_no_uq", "brin", "range")

_COLUMNS = """
  project_id uuid NOT NULL, span_id uuid NOT NULL, trace_id uuid NOT NULL,
  parent_span_id uuid, name varchar(128) NOT NULL, kind varchar(9) NOT NULL,
  status varchar(9) NOT NULL, started_at timestamptz NOT NULL,
  duration_ns bigint NOT NULL, provider varchar(64), model varchar(128),
  input_tokens integer, output_tokens integer, attributes jsonb, events jsonb,
  input jsonb, output jsonb, error jsonb,
  capture_policy_version integer NOT NULL DEFAULT 1, ingest_fingerprint bytea,
  input_sealed bytea, input_key_id uuid, output_sealed bytea, output_key_id uuid,
  fingerprint_keyed boolean NOT NULL DEFAULT false,
  created_at timestamptz NOT NULL DEFAULT now()
"""

_SHARED = """
CREATE TABLE projects (id uuid PRIMARY KEY, ingest_before timestamptz);
CREATE TABLE deleted_spans (
  project_id uuid, span_id uuid, deleted_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (project_id, span_id));
CREATE INDEX ix_deleted_spans_project_time
  ON deleted_spans (project_id, deleted_at, span_id);
"""

_TRACE_INDEXES = """
CREATE INDEX ix_spans_project_trace_time
  ON spans (project_id, trace_id, started_at, span_id);
CREATE INDEX ix_spans_project_trace_parent
  ON spans (project_id, trace_id, parent_span_id);
"""

_TIME_BTREE = """
CREATE INDEX ix_spans_project_time
  ON spans (project_id, started_at DESC, span_id DESC);
"""


def partition(day: int) -> str:
    return f"spans_d{day:02d}"


def ddl(variant: str, days: int) -> str:
    """The full schema as one script."""
    if variant not in VARIANTS:
        raise ValueError(f"unknown variant: {variant}")
    parts = [_SHARED]
    if variant == "range":
        parts.append(
            f"CREATE TABLE spans ({_COLUMNS}, "
            "PRIMARY KEY (project_id, span_id, started_at)) "
            "PARTITION BY RANGE (started_at);"
        )
        for day in range(days):
            start = generator.day_start(day, days)
            parts.append(
                f"CREATE TABLE {partition(day)} PARTITION OF spans FOR VALUES "
                f"FROM ('{start.isoformat()}') "
                f"TO ('{(start + timedelta(days=1)).isoformat()}');"
            )
        parts.append(
            "CREATE TABLE span_keys (project_id uuid, span_id uuid, "
            "fingerprint bytea NOT NULL, started_at timestamptz NOT NULL, "
            "PRIMARY KEY (project_id, span_id));"
        )
        parts += [_TIME_BTREE, _TRACE_INDEXES]
        owner = "span_keys"
    else:
        parts.append(
            f"CREATE TABLE spans ({_COLUMNS}, PRIMARY KEY (project_id, span_id));"
        )
        if variant == "current":
            # The baseline migration declared this second unique index too.
            parts.append(
                "ALTER TABLE spans ADD CONSTRAINT uq_spans_project_id_span_id "
                "UNIQUE (project_id, span_id);"
            )
        if variant != "brin":
            parts.append(_TIME_BTREE)
        else:
            parts.append(
                "CREATE INDEX brin_spans_started_at ON spans "
                "USING brin (started_at) WITH (pages_per_range = 32);"
            )
        parts.append(_TRACE_INDEXES)
        owner = "spans"
    # Stands for search text and usage estimates.
    parts.append(
        "CREATE TABLE derived (project_id uuid, span_id uuid, body text NOT NULL, "
        "PRIMARY KEY (project_id, span_id), FOREIGN KEY (project_id, span_id) "
        f"REFERENCES {owner} (project_id, span_id) ON DELETE CASCADE);"
    )
    return "\n".join(parts)
