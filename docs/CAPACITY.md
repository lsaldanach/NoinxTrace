# Capacity report

[Operations](OPERATIONS.md#capacity-experiment) · [Scaling](SCALING.md) · [Harness](../benchmarks/README.md)

First measured operating envelope (NT-31). It describes **one Windows laptop**, one API process on a single event loop and a throwaway PostgreSQL on the same machine. It is not a capacity promise for any deployment.

## Environment

| Item | Value |
| --- | --- |
| Product revision | `a430724`, no tracked product changes |
| Machine | Intel64 family 6 model 186, 16 logical CPUs, 23.7 GiB RAM, Windows 10.0.26300 |
| Runtime | CPython 3.12.16, PostgreSQL 16.2 with `initdb` defaults, loopback only |
| Server | In-process ASGI (no HTTP server or socket in the API path). The load generator shares its process and event loop, which lowers throughput and raises latency |
| Pools | Request pool 5 + 10 overflow, 1 s checkout timeout. Ingest in-flight 32. Two searches per project |
| Quotas | Ingest request quotas raised to burst 1,000 and 60,000 per minute, so they do not bound the run |

Percentiles use the nearest rank. p50 needs 20 samples, p95 needs 200 and p99 needs 1,000; a dash means the sample was too small. Ranges are the lowest and highest of the repetitions.

## Commands

From the repository root, one at a time on an otherwise idle machine:

```sh
python -B -m benchmarks.sdk --out <file outside the repository>
python -B -m benchmarks.server --pg-bin <PostgreSQL 16 bin> --out <file>
python -B -m benchmarks.server --pg-bin <bin> --scenarios recovery \
    --repetitions 1 --stranded-idle 135 --out <file>
```

Run each with the interpreter of the matching module environment.

## SDK overhead

A fake provider client answers at once, so each figure is the whole cost of the call. Seed 31; input of one 256 character message (70%), one of 4,000 characters (25%) or four of 4,000 (5%). Each mode ran three times in a fresh process with 400 warmup calls and 4,000 measured calls (12,000 pooled). The load is a closed loop: paced at 500 calls per second for metadata, content and unavailable, 200 for recovery, back to back for saturated. Times are microseconds.

| Mode | What it does | p50 | p95 | p99 | max | Peak RSS MiB |
| --- | --- | --- | --- | --- | --- | --- |
| baseline | No SDK | 4.6 | 11.5 | 18.8 | 639 | 30 |
| disabled | Wrapper with the default in-memory sink, no exporter, no content | 237 | 680 | 748 | 2,036 | 30 |
| metadata | Exporter to a local stub | 299 | 778 | 843 | 2,477 | 31 |
| content | Metadata plus captured text | 554 | 3,740 | 4,374 | 10,096 | 32 |
| unavailable | Content, nothing listening | 543 | 3,651 | 4,326 | 7,674 | 36 |
| saturated | Content, stub answers after 0.5 s | 430 | 3,429 | 4,113 | 7,221 | 36 |
| recovery | Content, stub stopped for 8 s | 656 | 3,693 | 5,228 | 14,145 | 34 |

The SDK has no off switch, so "disabled" still builds every span. Per-run p95 for disabled and metadata was bimodal (287 to 715 and 350 to 816 µs), so read those tails as a range.

Delivery, per run of 4,400 calls:

| Mode | Acknowledged | Dropped, by the SDK's own diagnostics | `flush(5)` ms | `shutdown(5)` ms |
| --- | --- | --- | --- | --- |
| metadata, content | 4,400 | 0 | 15 to 28 | under 1 |
| unavailable | 0 | 4,334 (3,320 queue full, 52 retries exhausted, 962 at shutdown); 66 still pending | 5,006 to 5,016 (timed out) | 5,003 to 5,007 (timed out) |
| saturated | 1,334 to 1,441 | 2,959 to 3,066, all queue full | about 5,000 (timed out) | 3,449 to 3,650 |
| recovery (queue 256, delivery deadline 3 s) | 2,841 to 2,943 | 1,457 to 1,559 (queue full and retries exhausted) | 3 to 24 | under 1 |

After the stub returned, the first acknowledgement arrived in 0.15 to 0.49 s. Spans dropped during an outage are not recovered. Every call returned normally in every mode.

## Server load

Ingest batches carry 20 spans. Ingest and search are open loops: latency is measured from the scheduled start, and at most 64 requests per stream are outstanding (the rest are counted as shed by the generator). A job is one 20 case `exact_match` run, timed until completed. Each scenario ran three times, each repetition on a new cluster, with 5 s of warmup discarded.

| Scenario | Offered per second (ingest batches, searches, jobs) | Duration |
| --- | --- | --- |
| steady | 5 (100 spans), 4, 0.5 | 60 s |
| saturation | 40 (800 spans), 20, 0.5 | 30 s |
| recovery | 5, 4, 0.5, database stopped from 20 to 30 s | 60 s |

### Steady

All 275 ingest requests, 220 searches and 27 jobs of each repetition succeeded.

| Measure | Median | Range |
| --- | --- | --- |
| Ingest p50 / p95 ms (n=275) | 163 / 238 | 155 to 211 / 229 to 1,974 |
| Search p50 / p95 ms (n=220) | 71 / 137 | 59 to 112 / 134 to 1,052 |
| Job completion p50 s (n=30) | 0.52 | 0.45 to 0.66 |
| Request pool wait p95 / max ms (n≈2,000) | 0 / 203 | 0 / 141 to 359 |
| Process peak RSS MiB | 121 | 107 to 122 |
| CPU cores used | 0.71 | 0.64 to 0.77 |
| Database growth MiB (6,000 spans) | 36.9 | 36.7 to 37.1 |
| Bytes per span, database growth | 6,446 | 6,420 to 6,484 |

The p99 is not published. WAL went from 16 to 80 MiB. Every acknowledged span was stored. One repetition of the three had a tail near 2 s with the same load; the cause was not investigated. Database growth includes job rows and indexes, so bytes per span is an upper figure for spans.

### Saturation

| Measure | Repetition 1 | 2 | 3 |
| --- | --- | --- | --- |
| Ingest batches accepted / 503 / shed | 117 / 407 / 476 | 118 / 366 / 573 | 73 / 246 / 742 (+2 timeouts) |
| Ingest batches succeeded per second | 3.9 | 4.0 | 2.4 |
| Ingest p50 s | 5.0 | 5.0 | 7.3 |
| Searches succeeded / 429 | 266 / 77 | 247 / 72 | 182 / 43 (+1 timeout) |
| Search p50 / p95 s | 4.1 / 8.5 | 3.9 / 8.4 | 5.6 / - |
| Jobs completed of 12 | 12 | 10 | 6 |
| Request pool checkout p50 / p95 / max s | 0.9 / 3.3 / 7.9 | 1.4 / 3.8 / 9.1 | 1.6 / 6.4 / 20.0 |
| CPU cores used | 0.98 | 0.97 | 0.78 |
| Peak RSS MiB | 126 | 127 | 127 |
| Spans acknowledged = stored | 5,000 | 3,080 | 2,200 |

The process used about one core: CPU in the API process is the first limit seen here, shared with the generator. Excess load was refused with 503 and 429, and no acknowledged span was lost. Recorded checkout times exceed the 1 s pool timeout; they probably include opening connections and event loop delay, which was not separated.

### Recovery

`pg_ctl stop -m immediate`, then start at 30 s. Times count from the start command.

| Measure | Range over 3 repetitions |
| --- | --- |
| PostgreSQL start | 5.5 to 6.2 s |
| First successful ingest | 6.3 to 7.2 s |
| Back to normal (5 s of successful ingest, each under twice the earlier p95) | 9.2 to 14.0 s |
| Failed ingest, all 503 | 77 to 81 |
| Failed searches: 503 / 500 | 36 to 39 / 25 to 26 |
| Failed job requests: 503 / 500 | 3 to 4 / 4 |
| Request pool checkout p95 | 2.0 s |
| Acknowledged spans missing after recovery | 0 |

The harness does not retry, so each failed ingest batch is what a client without retries would lose.

## Findings

Recorded here and not fixed in this change.

1. **Reads answer 500, not 503, while PostgreSQL is down.** The first request on a dead pooled connection returns 503. Later ones raise `ConnectionRefusedError` while connecting, which reaches the catch-all handler and is logged as `unhandled error ... type=ConnectionRefusedError`. Reproduced for trace search; the recovery runs show the same status on job requests. Ingest returns 503 correctly.
2. **A run accepted just before a database cut can stay unfinished.** After an immediate stop and restart, the run was still `running` after 15 s of reads only (3 of 3), and in a separate run after 135 s, longer than the 120 s lease. From reading the code, the runner inside the API only wakes on a new submission, while the separate runner process polls; neither recovery path was exercised here.
3. **SDK cost per call is high next to a bare call.** About 240 µs at p50 with no exporter, and milliseconds at p95 with content capture of the larger inputs. The growth with input size points to content processing; it was not profiled for this report.
4. **Ingest CPU bounds one API process.** A separate profile of 20 sequential 20 span batches spent about 0.6 of 3.6 s (profiler on) in regular expression search.

## Not measured

Docker Compose, a real HTTP server and network, API replicas, Linux, a separate load machine, PostgreSQL memory and lock time, oldest queued job age, provider-backed jobs (judge and replay), encryption at rest, retention running under load, long soak, data volumes beyond about 16,000 spans. The harness does not clean up its PostgreSQL if it is killed from outside; stop it with `pg_ctl` and remove the `noinxtrace-bench-pg-*` directory.
