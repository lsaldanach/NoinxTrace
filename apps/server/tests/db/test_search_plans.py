"""Record JSONB containment and full-text plans, sizes and write cost.

The fixtures are synthetic. The comparison runs on scratch tables, and one test
explains the real projection query. Each test prints its Markdown report, so the
CI log holds the evidence, and writes it under pytest's temporary directory.
"""

import asyncio
import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import sqlalchemy as sa

from app.db.models import Project, Span, SpanSearchText, Trace

_SPEC = importlib.util.spec_from_file_location(
    "search_bench", Path(__file__).with_name("search_bench.py")
)
bench = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(bench)

AT = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)


def test_pg_jsonb_containment_and_full_text_plans_sizes_and_write_cost(
    fresh_database, db_connect, tmp_path
):
    async def exercise():
        async with db_connect(fresh_database) as connection:
            # Small fixture: force the index paths so the plans show what each
            # index supports. A large run (see search_bench.py) leaves it off.
            return await bench.run(connection, 4000, force_index=True)

    result = asyncio.run(exercise())
    report = bench.report(result)
    (tmp_path / "search-plans.md").write_text(report, encoding="utf-8")
    print(report)

    # Without a project or window predicate only the text index can serve the
    # lookup, so each plan must use its GIN index.
    for label in ("rare term, no scope", "two terms, no scope"):
        assert "ix_bench_fts_document" in result["plans"][label]["fts"]["plan"]
        assert "ix_bench_jsonb_tokens" in result["plans"][label]["jsonb"]["plan"]
    # For single-word terms the two representations select the same rows.
    for variants in result["plans"].values():
        assert variants["fts"]["rows"] == variants["jsonb"]["rows"]
    for table, seconds in result["load_seconds"].items():
        assert seconds > 0
        assert result["sizes"][table]["heap"] > 0
    assert result["sizes"]["bench_fts"]["ix_bench_fts_document"] > 0
    assert result["sizes"]["bench_jsonb"]["ix_bench_jsonb_tokens"] > 0
    assert set(result["sizes"]["bench_none"]) == {"heap", "ix_bench_none_project_time"}


def test_pg_projection_query_uses_the_text_index(
    migrated_database, db_connect, tmp_path
):
    async def exercise():
        project = uuid4()
        words = [f"word{n:03d}" for n in range(200)]
        async with db_connect(migrated_database) as connection:
            await connection.execute(
                sa.insert(Project).values(
                    id=project, name="Synthetic project", search_text_enabled=True
                )
            )
            traces, spans, texts = [], [], []
            for number in range(600):
                trace_id, span_id = uuid4(), uuid4()
                started = AT + timedelta(minutes=number)
                traces.append(
                    {"project_id": project, "trace_id": trace_id, "started_at": started}
                )
                spans.append(
                    {
                        "project_id": project,
                        "span_id": span_id,
                        "trace_id": trace_id,
                        "name": "synthetic operation",
                        "kind": "model",
                        "status": "success",
                        "started_at": started,
                        "duration_ns": 1,
                        "capture_policy_version": 1,
                    }
                )
                texts.append(
                    {
                        "project_id": project,
                        "span_id": span_id,
                        "field": "input",
                        "trace_id": trace_id,
                        "started_at": started,
                        "body": f"{words[number % 200]} {words[(number * 7) % 200]} "
                        "filler text",
                    }
                )
            await connection.execute(sa.insert(Trace), traces)
            await connection.execute(sa.insert(Span), spans)
            await connection.execute(sa.insert(SpanSearchText), texts)
            await connection.execute(sa.text("ANALYZE span_search_text"))
            await connection.execute(sa.text("SET LOCAL enable_seqscan = off"))

            async def explain(sql, params):
                result = await connection.execute(
                    sa.text(f"EXPLAIN (ANALYZE, BUFFERS) {sql}"), params
                )
                return "\n".join(result.scalars())

            unscoped = await explain(
                "SELECT span_id FROM span_search_text "
                "WHERE document @@ phraseto_tsquery('simple'::regconfig, :term)",
                {"term": "word042"},
            )
            scoped = await explain(
                "SELECT span_id FROM span_search_text "
                "WHERE project_id = :project AND started_at >= :start "
                "AND started_at < :end AND field IN ('input', 'output') "
                "AND document @@ phraseto_tsquery('simple'::regconfig, :term) "
                "GROUP BY span_id, trace_id, started_at "
                "ORDER BY started_at DESC, span_id DESC LIMIT 21",
                {
                    "project": project,
                    "start": AT,
                    "end": AT + timedelta(days=1),
                    "term": "word042",
                },
            )
            sizes = dict(
                (
                    await connection.execute(
                        sa.text(
                            "SELECT indexname, pg_relation_size("
                            "('public.' || indexname)::regclass) FROM pg_indexes "
                            "WHERE tablename = 'span_search_text' ORDER BY indexname"
                        )
                    )
                )
                .tuples()
                .all()
            )
            return unscoped, scoped, sizes

    unscoped, scoped, sizes = asyncio.run(exercise())
    report = (
        "Projection query plans on 600 synthetic rows (sequential scans off)\n\n"
        f"Unscoped term lookup:\n{unscoped}\n\nScoped page query:\n{scoped}\n\n"
        f"Index bytes: {sizes}\n"
    )
    (tmp_path / "search-projection-plans.txt").write_text(report, encoding="utf-8")
    print(report)
    assert "ix_span_search_text_document" in unscoped
    assert "Seq Scan on span_search_text" not in scoped
    assert set(sizes) == {
        "pk_span_search_text",
        "ix_span_search_text_document",
        "ix_span_search_text_project_time",
    }
    assert all(size > 0 for size in sizes.values())
