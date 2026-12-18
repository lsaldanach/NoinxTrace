# Coordinator status

Run from the repository root with Python 3.10+, Git and GitHub CLI. Use a
`gh` version that supports `gh api --paginate --slurp` and authenticate on GitHub.
The script uses read-only GitHub requests and your existing local `origin` refs.

```console
python scripts/status.py
python scripts/status.py --json --strict
python scripts/status.py --repo owner/name --wait 17
python scripts/status.py --wait feature/status --interval 10 --timeout 120
```

The report covers local worktrees and changes, the last five commits and head
checks on `origin/main`, open PRs, and the ready and blocked issue queues. Branch
comparisons use the matching `origin` ref, with `origin/main` as the fallback.
`--repo` overrides the GitHub repository and uses the same local checkout.
Use `--json` for the full lists. The policy scan reports commit IDs with
`Co-authored-by:` trailers in the last 50 `origin/main` commits and in open PRs.

`--wait` resolves the pushed PR or repository branch head on each poll. Use a
PR number for a fork. It polls every 30 seconds by default (minimum 10) for up to
1,800 seconds. Three consecutive empty polls on the same head return `no checks`.
Success, neutral, and skipped conclusions count as passes. Waiting covers check
runs on the head SHA. Required checks and other merge rules remain on GitHub.

| Exit | Meaning |
| --- | --- |
| `0` | Report printed, checks passed, or no checks arrived after three polls. |
| `1` | A wait check failed or a command could not complete. |
| `2` | `--strict` found policy matches, or command-line arguments were invalid. |
| `3` | Wait timed out. |

Run offline tests with `python -B -m unittest discover -s scripts -v`.
