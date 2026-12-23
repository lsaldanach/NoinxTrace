"""SDK overhead: ``python -m benchmarks.sdk``.

Each mode and repetition runs in a fresh process. The instrumented call is a
synthetic model client that returns at once, so the figures are SDK time only.
"""

import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from benchmarks import distributions, environment, stats
from benchmarks.cluster import free_port
from benchmarks.loopback import require_loopback

ROOT = environment.ROOT
KEY = "synthetic-benchmark-key"
# name: exporter settings, stub delay and call rate. Rate 0 means back to back.
MODES = {
    "baseline": {"rate": 500},
    "disabled": {"rate": 500},
    "metadata": {"rate": 500, "export": True, "delay": 0.0},
    "content": {"rate": 500, "export": True, "capture": True, "delay": 0.0},
    "unavailable": {"rate": 500, "export": True, "capture": True},
    "saturated": {"rate": 0, "export": True, "capture": True, "delay": 0.5},
    "recovery": {"rate": 200, "export": True, "capture": True, "delay": 0.0},
}


class Stub:
    def __init__(self, delay: float, port: int = 0) -> None:
        self.process = subprocess.Popen(
            [sys.executable, "-B", "-m", "benchmarks.stub"]
            + [f"--delay={delay}", f"--port={port}"],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            text=True,
        )
        self.port = int(self.process.stdout.readline())

    def stop(self) -> None:
        self.process.kill()
        self.process.wait(timeout=10)


class _Completions:
    def __init__(self) -> None:
        self.response = None

    def create(self, **_):
        return self.response


def run_mode(name: str, calls: int, warmup: int) -> dict:
    """Measure one mode in this process. ``calls`` excludes the warm-up."""
    sys.path.insert(0, str(ROOT / "packages" / "sdk"))
    import noinxtrace
    from noinxtrace.capture import CapturePolicy
    from noinxtrace.wrappers.openai import wrap_openai

    assert Path(noinxtrace.__file__).is_relative_to(ROOT), (
        "not the SDK from this checkout"
    )
    mode = MODES[name]
    completions = _Completions()
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    stub = exporter = None
    port = 0
    if mode.get("export"):
        if "delay" in mode:
            stub = Stub(mode["delay"])
            port = stub.port
        else:
            port = free_port()  # nothing listens here
        endpoint = require_loopback(f"http://127.0.0.1:{port}")
        options = {}
        if name == "recovery":  # short limits so the outage shows within seconds
            options = {"delivery_deadline": 3.0, "max_queue_spans": 256}
        exporter = noinxtrace.BatchExporter(
            noinxtrace.HttpTransport(endpoint, KEY),
            noinxtrace.ExporterConfig(flush_at_exit=False, **options),
        )
        noinxtrace.init(exporter)
    else:
        noinxtrace.init()
    if name != "baseline":
        policy = CapturePolicy(
            capture_input=bool(mode.get("capture")),
            capture_output=bool(mode.get("capture")),
        )
        client = wrap_openai(client, policy=policy)

    inputs = []
    for size, texts in distributions.payloads(256):
        messages = [{"role": "user", "content": content} for content in texts]
        completions.response = SimpleNamespace(
            model="synthetic-model",
            usage=None,
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(role="assistant", content=texts[0])
                )
            ],
        )
        inputs.append((messages, completions.response, size))

    rss_before = environment.memory()[0]
    total = calls + warmup
    interval = 1 / mode["rate"] if mode["rate"] else 0
    samples = []
    by_size: dict[str, list[int]] = {}
    outage = recovery = None
    start = time.perf_counter()
    for number in range(total):
        if interval:
            pause = start + number * interval - time.perf_counter()
            if pause > 0:
                time.sleep(pause)
        if name == "recovery" and number == total // 3:
            stub.stop()
            outage = {"down_at": time.perf_counter()}
        if name == "recovery" and number == 2 * total // 3:
            stub = Stub(0.0, port)
            outage["up_at"] = time.perf_counter()
            outage["acked_at_up"] = exporter.diagnostics().acked_spans
        messages, completions.response, size = inputs[number % len(inputs)]
        begin = time.perf_counter_ns()
        client.chat.completions.create(model="synthetic-model", messages=messages)
        elapsed = time.perf_counter_ns() - begin
        if number >= warmup:
            samples.append(elapsed)
            by_size.setdefault(size, []).append(elapsed)
        if (
            outage
            and "up_at" in outage
            and recovery is None
            and exporter.diagnostics().acked_spans > outage["acked_at_up"]
        ):
            recovery = time.perf_counter() - outage["up_at"]
    seconds = time.perf_counter() - start
    while outage and recovery is None and time.perf_counter() - outage["up_at"] < 15:
        time.sleep(0.05)
        if exporter.diagnostics().acked_spans > outage["acked_at_up"]:
            recovery = time.perf_counter() - outage["up_at"]

    result = {
        "mode": name,
        "warmup": warmup,
        "seconds": round(seconds, 2),
        "achieved_rate": round(total / seconds),
        "samples_ns": samples,
        "by_size_us": {
            size: stats.summarize(values, scale=1000)
            for size, values in sorted(by_size.items())
        },
    }
    if exporter is not None:
        result["pending_before_flush"] = exporter.diagnostics().pending_spans
        begin = time.perf_counter()
        noinxtrace.flush(5.0)
        result["flush_ms"] = round((time.perf_counter() - begin) * 1000, 1)
        begin = time.perf_counter()
        report = noinxtrace.shutdown(5.0)
        result["shutdown_ms"] = round((time.perf_counter() - begin) * 1000, 1)
        result["diagnostics"] = {
            "received": report.received_spans,
            "acked": report.acked_spans,
            "dropped": report.dropped_spans,
            "pending": report.pending_spans,
            "retries": report.retries,
            "dropped_queue_full": report.dropped_queue_full,
            "dropped_retry_exhausted": report.dropped_retry_exhausted,
            "dropped_shutdown": report.dropped_shutdown,
            "sanitizer": report.dropped_sanitizer,
            "internal_errors": report.internal_errors,
            "last_error": report.last_error,
        }
    if outage is not None:
        result["outage_seconds"] = round(outage["up_at"] - outage["down_at"], 1)
        result["seconds_to_first_ack"] = recovery and round(recovery, 2)
    rss, peak = environment.memory()
    result["rss_growth_mib"] = round((rss - rss_before) / 1024**2, 1)
    result["peak_rss_mib"] = round(peak / 1024**2, 1)
    if stub is not None:
        stub.stop()
    return result


def aggregate(runs: list[dict]) -> dict:
    pooled = [value for run in runs for value in run["samples_ns"]]
    per_run = [stats.summarize(run["samples_ns"], scale=1000) for run in runs]
    for run in runs:
        del run["samples_ns"]
    return {
        "pooled_us": stats.summarize(pooled, scale=1000),
        "per_run_us": {
            key: stats.spread([item[key] for item in per_run])
            for key in ("p50", "p95", "p99")
        },
        "runs": runs,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quick", action="store_true", help="few seconds, smoke only")
    parser.add_argument("--repetitions", type=int, default=3, choices=range(1, 11))
    parser.add_argument("--modes", nargs="+", choices=MODES, default=list(MODES))
    parser.add_argument("--out", type=Path, help="JSON file outside the repository")
    parser.add_argument("--child", choices=MODES, help=argparse.SUPPRESS)
    parser.add_argument("--calls", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child:
        print(json.dumps(run_mode(args.child, args.calls, args.calls // 10)))
        return
    repetitions = 1 if args.quick else args.repetitions
    runs: dict[str, list] = {name: [] for name in args.modes}
    # Interleave the modes so slow drift of the machine does not favour one.
    for repetition in range(repetitions):
        for name in args.modes:
            calls = 400 if args.quick else 4000
            completed = subprocess.run(
                [sys.executable, "-B", "-m", "benchmarks.sdk"]
                + [f"--child={name}", f"--calls={calls}"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            if completed.returncode:
                raise SystemExit(completed.stderr[-4000:])
            runs[name].append(json.loads(completed.stdout))
            print(f"repetition {repetition + 1} {name} done", file=sys.stderr)
    result = {
        "environment": environment.capture(),
        "seed": distributions.SEED,
        "modes": {name: aggregate(items) for name, items in runs.items()},
    }
    out = args.out or Path(tempfile.gettempdir()) / "noinxtrace-bench-sdk.json"
    out.write_text(json.dumps(result, indent=2), encoding="utf-8")
    for name, item in result["modes"].items():
        print(name, item["pooled_us"], item["per_run_us"])
        for run in item["runs"]:
            print("  ", {k: v for k, v in run.items() if k != "mode"})


if __name__ == "__main__":
    main()
