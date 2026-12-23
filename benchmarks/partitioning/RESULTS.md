# Span partitioning results

Note: client and server shared one PC, which also had light file reads, git and
network activity during this run. The conclusions and limits are in
[D9](../../docs/ARCHITECTURE.md#d9--time-partitioning-for-spans).

The recorded commit is the branch revision before the merge; the benchmark code is
the same.

Seed 41. 4 ingest connections. 677.4 s in total.

Workload: spans 100000, cold_spans 20000, days 16, expired_days 4, repetitions 4, read_warmup 50, read_samples 300, dedup_batches 100, baseline_seconds 3.0, max_seconds 1500, warmup_pass True.

Environment: os Windows 10.0.26300, machine AMD64, processor Intel64 Family 6 Model 186 Stepping 2, GenuineIntel, logical_cpus 16, ram_gib 23.7, python 3.12.16, commit cd623e6, product_tree_modified False.

PostgreSQL: shared_buffers=256MB, work_mem=8MB, maintenance_work_mem=64MB, max_wal_size=512MB, checkpoint_timeout=30min, autovacuum=off, server_version=16.2, fsync=on, synchronous_commit=on, full_page_writes=on, wal_compression=off, enable_partition_pruning=on, plan_cache_mode=auto, jit=on.

Times are milliseconds as p50 / p95 / p99 (sample count). Other figures are the median of the repetitions with the range in brackets.

## Ingest, size and vacuum

| Measure | Current | Current, one unique | A: BRIN | B: range |
| --- | --- | --- | --- | --- |
| Spans/s | 15,219.5 (12,718–16,166) | 17,855.5 (16,708–17,921) | 18,800.5 (17,724–18,881) | 13,296.5 (12,675–13,337) |
| Batch ms | 19.578 / 41.771 / 105.706 (n=4016) | 18.033 / 32.665 / 41.925 (n=4016) | 17.096 / 29.994 / 36.273 (n=4016) | 22.249 / 38.2 / 52.549 (n=4016) |
| First fifth, batch p50 ms | 20.953 (20.881–22.251) | 21.109 (19.885–23.511) | 19.237 (18.761–20.235) | 26.105 (24.64–27.184) |
| Last fifth, batch p50 ms | 21.05 (18.075–32.228) | 17.139 (16.712–17.69) | 16.383 (16.308–16.608) | 20.929 (20.815–22.501) |
| ANALYZE during load s (not in spans/s) | 8.027 (7.578–8.187) | 7.98 (7.527–8.191) | 7.671 (7.546–7.761) | 4.158 (4.122–4.549) |
| ANALYZE statements | 69 (69–69) | 69 (69–69) | 69 (69–69) | 129 (129–129) |
| Most entries read per span, any index | 0.3 (0.3–0.3) | 0.3 (0.3–0.3) | 0.3 (0.3–0.3) | 0.3 (0.3–0.3) |
| Ingest WAL MiB | 131.894 (131.842–131.898) | 120.621 (120.616–120.627) | 106.8 (106.797–106.807) | 146.541 (146.481–146.604) |
| Spans table MiB | 37.742 (37.734–37.75) | 37.754 (37.75–37.773) | 37.75 (37.703–37.781) | 38.719 (38.672–38.742) |
| Spans indexes MiB | 34.422 (34.32–34.43) | 28.406 (28.398–28.422) | 18.84 (18.82–18.852) | 29.859 (29.758–29.984) |
| Key table MiB | – | – | – | 16.902 (16.867–16.922) |
| Spans at end, with dedup inserts, MiB | 91.684 (91.211–91.828) | 84.062 (83.766–84.312) | 71.453 (70.32–71.727) | 76.551 (76.414–76.836) |
| Vacuum after load, spans s | 0.532 (0.502–0.612) | 0.511 (0.509–0.523) | 0.518 (0.509–0.53) | 1.909 (1.874–1.94) |
| Vacuum after load, newest_partition s | – | – | – | 0.173 (0.17–0.19) |
| Vacuum after load, span_keys s | – | – | – | 0.104 (0.1–0.119) |
| Vacuum after load, derived s | 0.097 (0.09–0.103) | 0.095 (0.093–0.097) | 0.092 (0.089–0.093) | 0.093 (0.092–0.108) |
| Vacuum after retention, spans s | 0.599 (0.545–0.647) | 0.531 (0.517–1.287) | 0.604 (0.529–0.732) | 2.101 (2.08–2.285) |
| Vacuum after retention, newest_partition s | – | – | – | 0.39 (0.386–0.394) |
| Vacuum after retention, span_keys s | – | – | – | 0.119 (0.118–0.121) |
| Vacuum after retention, derived s | 0.1 (0.096–0.108) | 0.096 (0.093–0.411) | 0.095 (0.093–0.111) | 0.097 (0.095–0.097) |

## Load without statistics, 20000 spans

| Measure | Current | Current, one unique | A: BRIN | B: range |
| --- | --- | --- | --- | --- |
| Spans/s | 11,064.5 (8,842–12,364) | 11,085.5 (10,661–12,377) | 11,523.5 (9,205–12,561) | 12,573.5 (10,834–13,978) |
| First fifth, batch p50 ms | 21.021 (19.747–27.637) | 20.338 (17.448–21.261) | 19.939 (18.933–23.465) | 26.587 (21.483–52.047) |
| Last fifth, batch p50 ms | 34.222 (25.908–40.715) | 29.913 (25.192–33.397) | 25.79 (23.78–31.558) | 20.619 (19.322–22.257) |
| Most entries read per span, any index | 368.5 (368.4–368.6) | 368.45 (368.4–368.8) | 368.45 (368.1–368.7) | 0.3 (0.3–0.3) |

The risk of a new installation before its first ANALYZE. It is not a comparison of the layouts.

## Indexes (MiB, first repetition)

| Measure | Current | Current, one unique | A: BRIN | B: range |
| --- | --- | --- | --- | --- |
| brin_spans_started_at | – | – | 0.02 | – |
| derived_pkey | 1.81 | 1.81 | 1.82 | 1.81 |
| ix_spans_project_time | 9.61 | 9.66 | – | 9.2 |
| ix_spans_project_trace_parent | 2.9 | 2.9 | 2.9 | 3.23 |
| ix_spans_project_trace_time | 9.83 | 9.82 | 9.86 | 9.82 |
| span_keys_pkey | – | – | – | 6.11 |
| spans_pkey | 6.05 | 6.02 | 6.05 | 7.51 |
| uq_spans_project_id_span_id | 6.05 | – | – | – |

## Reads (ms)

| Measure | Current | Current, one unique | A: BRIN | B: range |
| --- | --- | --- | --- | --- |
| range_hour | 0.966 / 1.295 / 1.508 (n=1200) | 1.028 / 1.269 / 1.34 (n=1200) | 3.024 / 6.248 / 6.639 (n=1200) | 1.235 / 1.573 / 1.731 (n=1200) |
| range_day_totals | 1.017 / 1.958 / 2.15 (n=1200) | 1.036 / 1.99 / 2.127 (n=1200) | 3.145 / 7.973 / 19.137 (n=1200) | 1.144 / 2.34 / 2.526 (n=1200) |
| trace | 0.374 / 0.544 / 0.607 (n=1200) | 0.412 / 0.641 / 0.698 (n=1200) | 0.34 / 0.483 / 0.565 (n=1200) | 0.92 / 1.05 / 1.131 (n=1200) |
| trace_bounded | 0.324 / 0.459 / 0.561 (n=1200) | 0.389 / 0.523 / 0.591 (n=1200) | 0.412 / 0.611 / 0.689 (n=1200) | 1.017 / 1.219 / 1.414 (n=1200) |

## Plans

| Measure | Current | Current, one unique | A: BRIN | B: range |
| --- | --- | --- | --- | --- |
| range_hour | Bitmap Heap Scan, Bitmap Index Scan, Limit, Sort; ix_spans_project_time | Bitmap Heap Scan, Bitmap Index Scan, Limit, Sort; ix_spans_project_time | Bitmap Heap Scan, Bitmap Index Scan, BitmapAnd, Limit, Sort; brin_spans_started_at, ix_spans_project_trace_parent | Bitmap Heap Scan, Bitmap Index Scan, Limit, Sort; scanned 1, pruned 15 |
| range_hour (generic) | Bitmap Heap Scan, Bitmap Index Scan, Limit, Sort; ix_spans_project_time | Bitmap Heap Scan, Bitmap Index Scan, Limit, Sort; ix_spans_project_time | Bitmap Heap Scan, Bitmap Index Scan, BitmapAnd, Limit, Sort; brin_spans_started_at, ix_spans_project_trace_parent | Append, Bitmap Heap Scan, Bitmap Index Scan, Limit, Sort; scanned 1, pruned 15 |
| range_day_totals | Aggregate, Bitmap Heap Scan, Bitmap Index Scan; ix_spans_project_time | Aggregate, Bitmap Heap Scan, Bitmap Index Scan; ix_spans_project_time | Aggregate, Bitmap Heap Scan, Bitmap Index Scan, BitmapAnd; brin_spans_started_at, ix_spans_project_trace_parent | Aggregate, Bitmap Heap Scan, Bitmap Index Scan; scanned 1, pruned 15 |
| range_day_totals (generic) | Aggregate, Bitmap Heap Scan, Bitmap Index Scan; ix_spans_project_time | Aggregate, Bitmap Heap Scan, Bitmap Index Scan; ix_spans_project_time | Aggregate, Bitmap Heap Scan, Bitmap Index Scan, BitmapAnd; brin_spans_started_at, ix_spans_project_trace_parent | Aggregate, Append, Bitmap Heap Scan, Bitmap Index Scan; scanned 1, pruned 15 |
| trace | Index Scan, Limit; ix_spans_project_trace_time | Index Scan, Limit; ix_spans_project_trace_time | Index Scan, Limit; ix_spans_project_trace_time | Append, Index Scan, Limit; scanned 16, pruned 0 |
| trace (generic) | Index Scan, Limit; ix_spans_project_trace_time | Index Scan, Limit; ix_spans_project_trace_time | Index Scan, Limit; ix_spans_project_trace_time | Append, Index Scan, Limit; scanned 16, pruned 0 |
| trace_bounded | Index Scan, Limit; ix_spans_project_trace_time | Index Scan, Limit; ix_spans_project_trace_time | Index Scan, Limit; ix_spans_project_trace_time | Append, Index Scan, Limit; scanned 2, pruned 14 |
| trace_bounded (generic) | Index Scan, Limit; ix_spans_project_trace_time | Index Scan, Limit; ix_spans_project_trace_time | Index Scan, Limit; ix_spans_project_trace_time | Append, Index Scan, Limit; scanned 2, pruned 14 |

## Deduplication, batches of 100 (ms)

| Measure | Current | Current, one unique | A: BRIN | B: range |
| --- | --- | --- | --- | --- |
| new_recent | 12.936 / 15.964 / – (n=400) | 11.662 / 13.763 / – (n=400) | 11.466 / 14.016 / – (n=400) | 13.819 / 15.762 / – (n=400) |
| new_late | 12.643 / 15.408 / – (n=400) | 11.724 / 14.701 / – (n=400) | 11.15 / 14.096 / – (n=400) | 13.851 / 16.503 / – (n=400) |
| duplicate | 5.747 / 8.096 / – (n=400) | 5.675 / 7.117 / – (n=400) | 6.228 / 8.018 / – (n=400) | 3.855 / 4.563 / – (n=400) |
| conflict | 5.651 / 6.476 / – (n=400) | 5.953 / 7.548 / – (n=400) | 6.298 / 7.31 / – (n=400) | 3.812 / 4.937 / – (n=400) |
| conflict_moved | 6.205 / 7.609 / – (n=400) | 6.041 / 7.072 / – (n=400) | 6.245 / 7.285 / – (n=400) | 4.174 / 4.735 / – (n=400) |

## Correctness cases asserted

- Current: new; exact duplicate; conflict is atomic; late; out of order; retry after boundary; conflicting retry with changed start; concurrent duplicate; retry after expiry is discarded; boundary covers a purged marker; purged marker accepts a newer start.
- Current, one unique: new; exact duplicate; conflict is atomic; late; out of order; retry after boundary; conflicting retry with changed start; concurrent duplicate; retry after expiry is discarded; boundary covers a purged marker; purged marker accepts a newer start.
- A: BRIN: new; exact duplicate; conflict is atomic; late; out of order; retry after boundary; conflicting retry with changed start; concurrent duplicate; retry after expiry is discarded; boundary covers a purged marker; purged marker accepts a newer start.
- B: range: new; exact duplicate; conflict is atomic; late; out of order; retry after boundary; conflicting retry with changed start; concurrent duplicate; unique key without partition column refused; composite key alone allows a second copy; span without a partition is refused; retry after expiry is discarded; boundary covers a purged marker; purged marker accepts a newer start.

## Retention, one expired day

| Layout and method | Days, spans | Seconds | WAL bytes/span | DDL WAL bytes | Row batch ms | DDL ms, each sample |
| --- | --- | --- | --- | --- | --- | --- |
| Current, delete | 16, 63664 | 0.407 (0.255–0.641) | 1,201 (1,158–1,242) | 0 (0–0) | 8.8 / 16.093 / – (n=712) | – |
| Current, one unique, delete | 16, 63664 | 0.411 (0.269–0.664) | 1,203.5 (1,148–1,252) | 0 (0–0) | 8.851 / 16.038 / – (n=712) | – |
| A: BRIN, delete | 16, 63664 | 0.483 (0.31–0.873) | 1,215.5 (1,153–1,272) | 0 (0–0) | 10.139 / 18.986 / – (n=712) | – |
| B: range, detach | 8, 31832 | 0.524 (0.29–0.776) | 976 (918–1,039) | 282,908 (274,256–291,560) | 8.478 / 15.095 / – (n=356) | detach: 3.44, 3.09, 3.32, 77.73, 3.56, 181.92, 4.78, 123.2; drop_detached: 17.48, 15.36, 19.66, 23.83, 19.8, 20.55, 24.97, 22.96 |
| B: range, drop | 8, 31832 | 0.501 (0.32–0.796) | 954.5 (903–1,008) | 220,012 (216,984–223,016) | 8.541 / 16.2 / – (n=356) | drop: 21.21, 144, 21.03, 22.74, 19.19, 126.12, 23.42, 185.82 |

## Concurrent load while days expire (ms)

| Measure | Current | Current, one unique | A: BRIN | B: range |
| --- | --- | --- | --- | --- |
| read, baseline | 1.106 / 3.02 / 3.84 (n=5018), max 17.222 | 1.053 / 2.856 / 3.487 (n=5243), max 34.512 | 3.036 / 12.307 / 28.908 (n=2002), max 63.572 | 1.223 / 2.894 / 3.321 (n=5629), max 58.361 |
| read, during | 1.093 / 3.284 / 3.73 (n=2344), max 4.368 | 1.07 / 3.163 / 3.736 (n=2345), max 9.495 | 3.191 / 13.342 / 19.619 (n=1031), max 50.295 | 1.258 / 3.227 / 3.813 (n=2990), max 170.106 |
| write, baseline | 8.125 / 12.515 / 14.317 (n=1204), max 31.298 | 7.426 / 11.901 / 13.622 (n=1260), max 69.241 | 8.559 / 19.793 / – (n=907), max 47.516 | 7.66 / 11.264 / 13.404 (n=1366), max 33.561 |
| write, during | 8.67 / 13.038 / – (n=505), max 19.398 | 8.293 / 13.17 / – (n=516), max 21.917 | 8.482 / 16.667 / – (n=537), max 47.884 | 8.851 / 11.987 / – (n=659), max 176.372 |

Deletion marker bytes per row, with indexes: Current 230.1 (230.1–230.1), Current, one unique 230.1 (230.1–230.1), A: BRIN 232.7 (232.7–232.7), B: range 222.9 (222.9–222.9).
