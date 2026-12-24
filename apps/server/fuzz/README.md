# Fuzzing

[Repository map](../../../docs/STRUCTURE.md)

[Atheris](https://github.com/google/atheris) harnesses for the code that parses untrusted input or keeps secrets out of stored data. [The workflow](../../../.github/workflows/fuzzing.yml) runs each target for 60 seconds on pull requests that touch that code and for 10 minutes weekly. It is not a required check, and a clean run is not proof that no defect exists.

| Target | Code | Checked |
| --- | --- | --- |
| `fuzz_ingest.py` | Native decoding and v1 validation | Only the contract errors escape; accepted values re-encode unchanged |
| `fuzz_otlp_json.py`, `fuzz_otlp_protobuf.py` | OTLP decoding and mapping | Only the contract errors escape; an accepted batch also passes native validation and holds no content |
| `fuzz_search_filter.py` | Credential filter of the search projection | Listed credential shapes and values under credential keys never reach the text |
| `fuzz_request_parsers.py` | Search body, trace filters, cursors, ingest keys, media types | Only the documented errors escape; accepted values are within bounds |
| `fuzz_regex.py` | Bounded regex evaluator | Only `EvaluationError` escapes; results agree with Python `re` on generated patterns |
| [`fuzz_capture.py`](../../../packages/sdk/fuzz/fuzz_capture.py) | SDK capture filtering | Content never raises; listed secrets never appear; size and depth limits hold |

Every input also has a 5 second limit, so a pathologically slow regular expression fails the run.

## Run

Atheris publishes wheels for Linux x86_64 with CPython 3.12 to 3.14 only. From the repository root:

```sh
cd apps/server
uv sync --locked --python 3.12 --group fuzz --extra otlp
uv run --no-sync python fuzz/fuzz_ingest.py -max_total_time=60

cd ../../packages/sdk
uv sync --locked --python 3.12 --group fuzz
uv run --no-sync python fuzz/fuzz_capture.py -max_total_time=60
```

Without `-max_total_time` a target runs until it fails or is stopped. Seeds are built at start from the contract and OTLP fixtures or from the harness. To keep what a run finds, pass a corpus directory outside the repository as the first argument. Other [libFuzzer options](https://llvm.org/docs/LibFuzzer.html#options) work too.

On Windows or macOS, use a Linux container. This shell is opened from the repository root and copies the checkout, so it never writes to it:

```sh
docker run --rm -it -v "$PWD:/src:ro" python:3.12-slim sh -c '
  pip install --quiet uv==0.14.0 &&
  mkdir /work && cd /src &&
  tar --exclude=.git --exclude=.venv --exclude=node_modules -cf - . | tar -xf - -C /work &&
  cd /work && exec sh'
```

In Git Bash on Windows, set `MSYS_NO_PATHCONV=1` and replace `$PWD` with `$(pwd -W)`.

## Reproduce a failure

A failing run writes the input to a `crash-` or `timeout-` file. CI uploads it as the `fuzz-crashes-server` or `fuzz-crashes-sdk` artifact for 7 days. Logs and artifacts of this public repository are public, so treat a finding from CI as already disclosed and fix it first. Set up the environment as above and pass the file to the same target:

```sh
uv run --no-sync python fuzz/fuzz_ingest.py /path/to/fuzz_ingest-crash-0123abcd
```

Add `-minimize_crash=1 -max_total_time=60` to shrink it. Turn the minimal input into a test under `tests/` together with the fix. Report a security-relevant finding [privately](../../../SECURITY.md) instead of opening an issue or a pull request with the input.
