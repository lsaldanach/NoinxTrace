# Repository status

Run from the repository root with Python 3.10+, Git and GitHub CLI. Use a
`gh` version that supports `gh api --paginate --slurp` and authenticate on GitHub.
The script uses read-only GitHub requests and your existing local `origin` refs.

```console
python scripts/status.py
python scripts/status.py --json
python scripts/status.py --repo owner/name --wait 17
python scripts/status.py --wait feature/status --interval 10 --timeout 120
```

The report covers local worktrees and changes, the last five commits and head
checks on `origin/main`, open PRs, and the ready and blocked issue queues. Branch
comparisons use the matching `origin` ref, with `origin/main` as the fallback.
`--repo` overrides the GitHub repository and uses the same local checkout.
Use `--json` for the full lists.

`--wait` resolves the pushed PR or repository branch head on each poll. Use a
PR number for a fork. It polls every 30 seconds by default (minimum 10) for up to
1,800 seconds. Three consecutive empty polls on the same head return `no checks`.
Success, neutral, and skipped conclusions count as passes. Waiting covers check
runs on the head SHA. Required checks and other merge rules remain on GitHub.

| Exit | Meaning |
| --- | --- |
| `0` | Report printed, checks passed, or no checks arrived after three polls. |
| `1` | A wait check failed or a command could not complete. |
| `2` | Command-line arguments were invalid. |
| `3` | Wait timed out. |

Run offline tests with `python -B -m unittest discover -s scripts -v`.

# Evaluation command

`evaluation.py` creates datasets and runs offline regressions through a signed-in
session on the local API. It needs Python 3.10+ and nothing else. See the
[walkthrough](../docs/GETTING-STARTED.md#run-a-regression-evaluation).

```console
python scripts/evaluation.py create-dataset --project ID --name NAME
python scripts/evaluation.py add-revision --project ID --dataset ID --file cases.json
python scripts/evaluation.py run --project ID --file run.json [--dataset ID] [--revision ID]
    [--baseline ID] [--wait] [--timeout SECONDS] [--idempotency-key KEY]
python scripts/evaluation.py show --project ID --run ID
```

`cases.json` is the [revision body](../docs/CONTRACTS.md#dataset-revisions).
`run.json` is the [run body](../apps/server/app/evaluation/README.md#run-lifecycle).
The three ID flags of `run` set `dataset_id`, `revision_id` and
`baseline_run_id`, so one file works for any dataset. `--timeout` applies to
`--wait` and defaults to 120 seconds. Both files are limited to 256 KiB.

The username and password are typed at prompts, so all standard streams must be
a terminal. The command accepts a literal loopback `--api-url` only, ignores
proxies and redirects, ends its session and prints IDs, statuses, counts and case
positions, never case values or outputs.

| Exit | Meaning |
| --- | --- |
| `0` | The command finished. A printed result is `passed`; `run` without `--wait` was accepted. |
| `1` | The command could not complete. |
| `2` | Command-line arguments were invalid. |
| `10` | The run is `regressed`: regressions, failures below the threshold, skipped cases or evaluator errors. |
| `20` | The run ended with `infrastructure_error`. |
| `30` | The run was cancelled. |
| `40` | The run is still queued or running. Use `show`. |
| `50` | Unknown outcome: a write may have happened. |

After an unknown `run` outcome, repeat the same command and file with the printed
`--idempotency-key`. The API returns the same run and creates no duplicate. A
repeated `create-dataset` may create a second dataset. A repeated `add-revision`
returns HTTP 409 if the version was stored.
