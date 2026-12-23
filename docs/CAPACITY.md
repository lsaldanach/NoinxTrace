# Capacity report

[Operations](OPERATIONS.md#capacity-experiment) · [Scaling](SCALING.md) · [Harness](../benchmarks/README.md)

First measured operating envelope (NT-31). It describes **one Windows laptop**, one API process on a single event loop and a throwaway PostgreSQL on the same machine. It is not a capacity promise for any deployment.

## Environment

| Item | Value |
| --- | --- |
| Product revision | `d4a236b`; harness committed as `26194d2` plus the accounting fixes shipped with this report |
| Machine | Intel64 family 6 model 186, 16 logical CPUs, 23.7 GiB RAM, Windows 10.0.26300 |
| Runtime | CPython 3.12.16, PostgreSQL 16.2 with `initdb` defaults, loopback only |
| Server | In-process ASGI (no HTTP server or socket in the API path). The load generator shares its process and event loop, which lowers throughput and raises latency |
| Pools | Request pool 5 + 10 overflow, 1 s checkout timeout. Ingest in-flight 32. Two searches per project |
| Quotas | Ingest request quotas raised to burst 1,000 and 60,000 per minute, so they do not bound the run |

Server percentiles cover successful requests scheduled after the warmup; shed requests and pool checkouts are also counted after it only. Succeeded per second is those successes over the time from the end of the warmup to the last completion. CPU and memory are of the harness process (API and generator), without PostgreSQL; RSS is sampled once per second. Pool checkout times have about 16 ms resolution on Windows. Percentiles use the nearest rank. p50 needs 20 samples, p95 needs 200 and p99 needs 1,000; a dash means the sample was too small. Ranges are the lowest and highest of the repetitions.

The machine was not fully idle: file searches and edits ran beside part of the measurements. No tests, builds or other databases under load did.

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
| baseline | No SDK | 5.6 | 21.1 | 23.4 | 452 | 30 |
| disabled | Wrapper with the default in-memory sink, no exporter, no content | 237 | 707 | 799 | 6,305 | 30 |
| metadata | Exporter to a local stub | 354 | 849 | 956 | 1,378 | 31 |
| content | Metadata plus captured text | 622 | 3,531 | 4,418 | 6,402 | 32 |
| unavailable | Content, nothing listening | 587 | 3,544 | 4,428 | 8,560 | 36 |
| saturated | Content, stub answers after 0.5 s | 451 | 3,863 | 4,320 | 11,941 | 36 |
| recovery | Content, stub stopped for 8 s | 642 | 3,892 | 5,849 | 18,556 | 33 |

The SDK has no off switch, so "disabled" still builds every span. Per-run figures vary widely on this machine: baseline p50 4.5 to 14.4 µs, disabled p95 260 to 747 µs, metadata p50 290 to 694 µs. Read small differences between modes as noise.

Delivery, per run of 4,400 calls:

| Mode | Acknowledged | Dropped, by the SDK's own diagnostics | `flush(5)` ms | `shutdown(5)` ms |
| --- | --- | --- | --- | --- |
| metadata, content | 4,400 | 0 | 15 to 27 | under 1 |
| unavailable | 0 | 4,334 to 4,400 (3,320 queue full, 52 to 118 retries exhausted, 962 at shutdown); 0 to 66 still pending | 4,990 to 5,011 (timed out) | 5,002 to 5,015 (timed out) |
| saturated | 1,400 to 1,476 | 2,924 to 3,000, all queue full | 5,005 to 5,012 (timed out) | 3,443 to 3,716 |
| recovery (queue 256, delivery deadline 3 s) | 2,928 to 2,973 | 1,427 to 1,472 (queue full and retries exhausted) | 16 to 28 | under 2 |

After the stub returned, the first acknowledgement arrived in 0.17 to 0.39 s. Spans dropped during an outage are not recovered. Every call returned normally in every mode.

## Server load

Ingest batches carry 20 spans. Ingest and search are open loops: latency is measured from the scheduled start, and at most 64 requests per stream are outstanding (the rest are counted as shed by the generator). A job is one 20 case `exact_match` run, timed until completed. Each scenario ran three times, each repetition on a new cluster, with 5 s of warmup discarded. Between scenarios the harness waits up to 60 s for queued jobs; none were left.

| Scenario | Offered per second (ingest batches, searches, jobs) | Duration |
| --- | --- | --- |
| steady | 5 (100 spans), 4, 0.5 | 60 s |
| saturation | 40 (800 spans), 20, 0.5 | 30 s |
| recovery | 5, 4, 0.5, database stopped from 20 to 30 s | 60 s |

### Steady

| Measure | Repetition 1 | 2 | 3 |
| --- | --- | --- | --- |
| Ingest succeeded / 503, of 275 | 266 / 9 | 275 / 0 | 264 / 11 |
| Ingest p50 / p95 ms | 176 / 4,395 | 162 / 238 | 172 / 4,949 |
| Ingest max ms | 6,059 | 404 | 7,172 |
| Searches succeeded / 429, of 220 | 217 / 3 | 220 / 0 | 216 / 4 |
| Search p50 / p95 ms | 77 / 2,618 | 67 / 138 | 90 / 3,118 |
| Jobs completed of 27, p50 ms | 27, 555 | 27, 533 | 27, 547 |
| Request pool checkout p95 / max ms | 390 / 1,546 | 0 / 16 | 469 / 2,187 |
| Peak RSS MiB | 112 | 120 | 123 |
| CPU cores used | 0.72 | 0.70 | 0.70 |
| Spans acknowledged = stored | 5,820 | 6,000 | 5,780 |
| Database growth MiB | 36.0 | 36.8 | 36.0 |
| Bytes per span, database growth | 6,494 | 6,425 | 6,538 |

The steady load was not steady in repetitions 1 and 3: ingest p95 rose to 4.4 to 4.9 s, some ingest requests got 503 and some searches 429. Repetition 2 had none of this. The cause was not investigated, so this load cannot be called sustainable on this machine. The p99 is not published. WAL went from 16 to 80 MiB. Every acknowledged span was stored. Database growth includes job rows and indexes, so bytes per span is an upper figure for spans.

### Saturation

| Measure | Repetition 1 | 2 | 3 |
| --- | --- | --- | --- |
| Ingest batches accepted / 503 / shed | 116 / 363 / 521 | 116 / 372 / 512 | 115 / 400 / 485 |
| Ingest batches succeeded per second | 4.0 | 4.0 | 3.9 |
| Ingest p50 s | 5.0 | 5.6 | 5.8 |
| Searches succeeded / 429 / shed | 249 / 77 / 174 | 262 / 71 / 167 | 257 / 70 / 173 |
| Search p50 / p95 s | 4.0 / 8.8 | 3.9 / 7.9 | 4.1 / 7.8 |
| Jobs completed of 12 | 10 | 12 | 10 |
| Request pool checkout p50 / p95 / max s | 1.4 / 4.3 / 11.0 | 1.4 / 4.2 / 8.1 | 1.5 / 3.4 / 9.1 |
| CPU cores used | 0.98 | 0.98 | 0.98 |
| Peak RSS MiB | 126 | 127 | 127 |
| Spans acknowledged = stored | 3,160 | 3,080 | 3,020 |

The process used about one core: CPU in the API process is the first limit seen here, shared with the generator. Excess load was refused with 503 and 429, and no acknowledged span was lost. A job not completed within 15 s, or refused with 429, counts as not completed. Recorded checkout times exceed the 1 s pool timeout; they probably include opening connections and event loop delay, which was not separated.

### Recovery

`pg_ctl stop -m immediate`, then start at 30 s. Times count from the start command.

| Measure | Range over 3 repetitions |
| --- | --- |
| PostgreSQL start | 4.9 to 5.2 s |
| First successful ingest | 5.9 to 6.1 s |
| Back to normal (first request of 5 s of successful ingest, each under twice the earlier p95, completes) | 8.2 to 11.6 s |
| Failed ingest, all 503 | 75 to 77 |
| Failed searches: 503 / 500 | 34 to 37 / 25 to 27 |
| Failed job requests: 503 / 500 | 4 to 6 / 2 to 4 |
| Request pool checkout p95 | 2.0 s |
| Acknowledged spans missing after recovery | 0 |

The harness does not retry, so each failed ingest batch is what a client without retries would lose.

## Findings

Recorded here and not fixed in this change.

1. **Reads answer 500, not 503, while PostgreSQL is down.** The first request on a dead pooled connection returns 503. Later ones raise `ConnectionRefusedError` while connecting, which reaches the catch-all handler and is logged as `unhandled error ... type=ConnectionRefusedError`. Reproduced for trace search; the recovery runs show the same status on job requests. Ingest returns 503 correctly. Corrected afterwards by NT-48; the figures above come from the runs before that change.
2. **A run accepted just before a database cut can stay unfinished.** After an immediate stop and restart, the run was still `running` after 15 s of reads only (3 of 3 repetitions), and in a separate run after 135 s, longer than the 120 s lease. From reading the code, the runner inside the API only wakes on a new submission, while the separate runner process polls; neither recovery path was exercised here. NT-49 later added a periodic scan to the runner inside the API ([recovery](../apps/server/app/evaluation/README.md#recovery)); these measurements were not repeated.
3. **SDK cost per call is high next to a bare call.** About 240 µs at p50 with no exporter, and milliseconds at p95 with content capture of the larger inputs. The growth with input size points to content processing; it was not profiled for this report.
4. **A moderate load stalled in 2 of 3 repetitions.** At 5 batches per second, ingest p95 reached seconds and requests were refused, as shown under [Steady](#steady). The cause is unknown. The runs started from a new database, so the [stale plan of a new installation](OPERATIONS.md#planner-statistics-after-installing) probably applied; whether it contributed was not measured.

## Not measured

Docker Compose, a real HTTP server and network, API replicas, Linux, a separate load machine, PostgreSQL memory and lock time, oldest queued job age, provider-backed jobs (judge and replay), encryption at rest, retention running under load, long soak, data volumes beyond about 16,000 spans. The harness does not clean up its PostgreSQL if it is killed from outside; stop it with `pg_ctl` and remove the `noinxtrace-bench-pg-*` directory.
