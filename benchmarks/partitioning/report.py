"""Turn a run's JSON into the Markdown results table.

``python -m benchmarks.partitioning.report <results.json>`` prints it.
"""

import json
import sys
from pathlib import Path

from benchmarks.partitioning import schema

MIB = 1024 * 1024
_LABELS = {
    "current": "Current",
    "current_no_uq": "Current, one unique",
    "brin": "A: BRIN",
    "range": "B: range",
}


def number(value) -> str:
    if value is None:
        return "–"
    return f"{value:,.3f}".rstrip("0").rstrip(".")


def spread(figure: dict, scale: float = 1) -> str:
    """``median (min to max)`` across repetitions."""
    if figure["median"] is None:
        return "–"
    median, low, high = (number(figure[k] / scale) for k in ("median", "min", "max"))
    return f"{median} ({low}–{high})"


def timing(figure: dict) -> str:
    """``p50 / p95 / p99 (n)``; a dash marks a sample too small to publish."""
    values = " / ".join(number(figure[key]) for key in ("p50", "p95", "p99"))
    return f"{values} (n={figure['n']})"


def plan(shape: dict) -> str:
    text = ", ".join(shape["nodes"])
    if shape["indexes"]:
        text += "; " + ", ".join(shape["indexes"])
    if "partitions_scanned" in shape:
        text += (
            f"; scanned {shape['partitions_scanned']}, "
            f"pruned {shape['partitions_pruned']}"
        )
    return text


def table(title: str, names: list[str], rows: list[tuple]) -> str:
    lines = [
        f"## {title}",
        "",
        "| Measure | " + " | ".join(_LABELS[n] for n in names) + " |",
        "| --- |" + " --- |" * len(names),
    ]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join(lines) + "\n"


def render(report: dict) -> str:
    summary = report["summary"]
    names = [name for name in schema.VARIANTS if name in summary]

    def row(label, select) -> tuple:
        return (label, *(select(summary[name]) for name in names))

    first = summary[names[0]]
    out = ["# Span partitioning results", ""]
    if report["quick"]:
        out += ["**Quick run: a wiring check, not evidence.**", ""]
    if report["stopped"]:
        out += [f"**Stopped early: {report['stopped']}.**", ""]
    out += [
        (
            f"Seed {report['seed']}. {report['writers']} ingest connections. "
            f"{report['total_seconds']} s in total."
        ),
        "",
        "Workload: " + ", ".join(f"{k} {v}" for k, v in report["config"].items()) + ".",
        "",
        "Environment: "
        + (", ".join(f"{k} {v}" for k, v in report["environment"].items()) + "."),
        "",
        "PostgreSQL: "
        + ", ".join(f"{k}={v}" for k, v in report["settings"].items())
        + ".",
        "",
        (
            "Times are milliseconds as p50 / p95 / p99 (sample count). Other figures "
            "are the median of the repetitions with the range in brackets."
        ),
        "",
    ]
    out.append(
        table(
            "Ingest, size and vacuum",
            names,
            [
                row("Spans/s", lambda s: spread(s["ingest_spans_per_second"])),
                row("Batch ms", lambda s: timing(s["ingest_batch_ms"])),
                row("First fifth, batch p50 ms", lambda s: spread(s["first_fifth_ms"])),
                row("Last fifth, batch p50 ms", lambda s: spread(s["last_fifth_ms"])),
                row(
                    "ANALYZE during load s (not in spans/s)",
                    lambda s: spread(s["analyze_seconds"]),
                ),
                row("ANALYZE statements", lambda s: spread(s["analyze_runs"])),
                row(
                    "Most entries read per span, any index",
                    lambda s: spread(s["reads_per_span"]),
                ),
                row("Ingest WAL MiB", lambda s: spread(s["ingest_wal_bytes"], MIB)),
                row(
                    "Spans table MiB",
                    lambda s: spread(s["size_bytes"]["spans"]["table_bytes"], MIB),
                ),
                row(
                    "Spans indexes MiB",
                    lambda s: spread(s["size_bytes"]["spans"]["index_bytes"], MIB),
                ),
                row(
                    "Key table MiB",
                    lambda s: (
                        spread(
                            {
                                k: s["size_bytes"]["span_keys"]["table_bytes"][k]
                                + s["size_bytes"]["span_keys"]["index_bytes"][k]
                                for k in ("median", "min", "max")
                            },
                            MIB,
                        )
                        if "span_keys" in s["size_bytes"]
                        else "–"
                    ),
                ),
                row(
                    "Spans at end, with dedup inserts, MiB",
                    lambda s: spread(s["spans_bytes_after_retention"], MIB),
                ),
                *(
                    row(
                        f"Vacuum {when.removeprefix('vacuum_').replace('_', ' ')}, "
                        f"{target} s",
                        lambda s, w=when, t=target: (
                            spread(s["vacuum_seconds"][w][t])
                            if t in s["vacuum_seconds"][w]
                            else "–"
                        ),
                    )
                    for when in ("vacuum_after_load", "vacuum_after_retention")
                    for target in ("spans", "newest_partition", "span_keys", "derived")
                ),
            ],
        )
    )
    cold = [
        row(label, lambda s, k=key: spread(s["cold"][k]))
        for label, key in (
            ("Spans/s", "spans_per_second"),
            ("First fifth, batch p50 ms", "first_fifth_ms"),
            ("Last fifth, batch p50 ms", "last_fifth_ms"),
            ("Most entries read per span, any index", "reads_per_span"),
        )
    ]
    out.append(
        table(
            f"Load without statistics, {report['config']['cold_spans']} spans",
            names,
            cold,
        )
        + "\nThe risk of a new installation before its first ANALYZE. It is not "
        "a comparison of the layouts.\n"
    )
    out.append(
        table(
            "Indexes (MiB, first repetition)",
            names,
            [
                row(
                    index,
                    lambda s, i=index: (
                        number(round(s["index_bytes"][i] / MIB, 2))
                        if i in s["index_bytes"]
                        else "–"
                    ),
                )
                for index in sorted(
                    {i for n in names for i in summary[n]["index_bytes"]}
                )
            ],
        )
    )
    out.append(
        table(
            "Reads (ms)",
            names,
            [
                row(read, lambda s, r=read: timing(s["reads_ms"][r]))
                for read in first["reads_ms"]
            ],
        )
    )
    out.append(
        table(
            "Plans",
            names,
            [
                row(read, lambda s, r=read: plan(s["plans"][r]))
                for read in first["plans"]
            ],
        )
    )
    out.append(
        table(
            "Deduplication, batches of 100 (ms)",
            names,
            [
                row(kind, lambda s, k=kind: timing(s["dedup_ms"][k]))
                for kind in first["dedup_ms"]
            ],
        )
    )
    cases = ["## Correctness cases asserted", ""]
    cases += [f"- {_LABELS[n]}: {'; '.join(summary[n]['cases'])}." for n in names]
    out.append("\n".join(cases) + "\n")

    methods = [(n, m) for n in names for m in summary[n]["retention"]]
    lines = [
        "## Retention, one expired day",
        "",
        (
            "| Layout and method | Days, spans | Seconds | WAL bytes/span "
            "| DDL WAL bytes | Row batch ms | DDL ms, each sample |"
        ),
        "| --- |" + " --- |" * 6,
    ]
    for name, method in methods:
        r = summary[name]["retention"][method]
        ddl = "; ".join(
            f"{k}: {', '.join(map(number, v))}" for k, v in r["ddl_ms"].items()
        )
        lines.append(
            f"| {_LABELS[name]}, {method} | {r['days']}, {r['spans_removed']} "
            f"| {spread(r['seconds'])} | {spread(r['wal_bytes_per_span'])} "
            f"| {spread(r['wal_ddl_bytes'])} | {timing(r['batch_ms'])} | {ddl or '–'} |"
        )
    out.append("\n".join(lines) + "\n")
    probes = [
        row(
            f"{kind}, {window}",
            lambda s, w=window, k=kind: (
                f"{timing(s['probes_ms'][w][k])}, "
                f"max {number(s['probes_ms'][w][k]['max'])}"
            ),
        )
        for kind in ("read", "write")
        for window in ("baseline", "during")
    ]
    out.append(table("Concurrent load while days expire (ms)", names, probes))
    out.append(
        "Deletion marker bytes per row, with indexes: "
        + ", ".join(
            f"{_LABELS[n]} {spread(summary[n]['marker_bytes_per_row'])}" for n in names
        )
        + ".\n"
    )
    return "\n".join(out)


def main() -> None:
    report = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    # Bytes, so that Windows writes UTF-8 with LF when redirected.
    sys.stdout.buffer.write(render(report).encode("utf-8"))


if __name__ == "__main__":
    main()
