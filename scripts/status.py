"""Report local and GitHub state for the project coordinator."""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from urllib.parse import quote


ORIGIN_MAIN = "refs/remotes/origin/main"
# Override gh's default of 30 without imposing a small list cutoff.
LIST_LIMIT = str(2**31 - 1)
REPO_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+")
CO_AUTHOR = re.compile(r"^Co-authored-by:", re.IGNORECASE | re.MULTILINE)
PASS_CONCLUSIONS = {"success", "neutral", "skipped"}
PR_COMMITS = """
query($owner: String!, $name: String!, $number: Int!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      commits(first: 100, after: $endCursor) {
        nodes { commit { oid message } }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""


class StatusError(Exception):
    """An error safe to display without subprocess diagnostics."""


class Client:
    def __init__(self, runner):
        self.runner = runner
        self.env = {**os.environ, "GH_HOST": "github.com", "GH_PROMPT_DISABLED": "1",
                    "GIT_NO_LAZY_FETCH": "1"}

    def run(self, *args, action, input_text=None, missing_ok=False, timeout=60):
        input_args = {"stdin": subprocess.DEVNULL} if input_text is None else {"input": input_text}
        try:
            result = self.runner(
                list(args), capture_output=True, encoding="utf-8", errors="replace",
                env=self.env, timeout=timeout, **input_args,
            )
        except FileNotFoundError:
            raise StatusError(f"{args[0]} is not installed or is not on PATH") from None
        except OSError:
            raise StatusError(f"could not run {args[0]}") from None
        if missing_ok and result.returncode == 1:
            return None
        if result.returncode:
            raise StatusError(action)
        return result.stdout

    def gh(self, *args, action, timeout=60):
        return json.loads(self.run("gh", *args, action=action, timeout=timeout))

    def api(self, endpoint, *args, action, timeout=60):
        return self.gh("api", endpoint, "--hostname", "github.com", *args,
                       action=action, timeout=timeout)

    def repo(self, override):
        self.run("gh", "auth", "status", "--hostname", "github.com",
                 action="gh is not authenticated on github.com (check gh auth status)")
        repo = override
        if repo is None:
            repo = self.gh("repo", "view", "--json", "nameWithOwner",
                           action="could not detect repository (use --repo owner/name)")["nameWithOwner"]
        if not REPO_NAME.fullmatch(repo) or repo.split("/")[1] in {".", ".."}:
            raise StatusError("repository must be in owner/name form")
        return repo

    def check_runs(self, repo, sha, timeout=60):
        if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", sha):
            raise StatusError("invalid commit SHA")
        pages = self.api(f"repos/{repo}/commits/{sha}/check-runs?per_page=100",
                         "--paginate", "--slurp", action="could not read commit checks",
                         timeout=timeout)
        return [run for page in pages for run in page["check_runs"]]

    def head(self, repo, target, timeout):
        if target.isascii() and target.isdecimal():
            return self.gh("pr", "view", target, "--repo", repo, "--json", "headRefOid",
                           action="could not resolve PR head", timeout=timeout)["headRefOid"]
        branch = quote(target, safe="")
        return self.api(f"repos/{repo}/git/ref/heads/{branch}",
                        action="could not resolve branch head", timeout=timeout)["object"]["sha"]

    def pr_commits(self, repo, number):
        owner, name = repo.split("/")
        pages = self.api("graphql", "--paginate", "--slurp", "-f", f"query={PR_COMMITS}",
                         "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}",
                         action="could not read PR commits")
        for page in pages:
            if page.get("errors"):
                raise StatusError("could not read PR commits")
            commits = page["data"]["repository"]["pullRequest"]["commits"]
            for node in commits["nodes"]:
                yield node["commit"]


def summarize_checks(runs):
    summary = {"passed": 0, "failed": 0, "pending": 0, "failing_names": []}
    for run in runs:
        if "context" in run:  # Legacy status context from a PR rollup.
            state = run["state"].lower()
            pending = state in {"pending", "expected"}
            passed = state == "success"
            name = run["context"]
        else:
            conclusion = run.get("conclusion")
            pending = conclusion is None and run["status"].lower() != "completed"
            passed = (conclusion or "").lower() in PASS_CONCLUSIONS
            name = run["name"]
        if pending:
            summary["pending"] += 1
        elif passed:
            summary["passed"] += 1
        else:
            summary["failed"] += 1
            summary["failing_names"].append(name)
    return summary


def has_co_author(client, message):
    if not CO_AUTHOR.search(message):
        return False
    trailers = client.run("git", "interpret-trailers", "--parse", "--no-divider", input_text=message,
                          action="could not parse commit trailers")
    return bool(CO_AUTHOR.search(trailers))


def ahead_behind(client, branch):
    if branch is None:
        return None, None, None
    remote = f"refs/remotes/origin/{branch}"
    if client.run("git", "rev-parse", "--verify", "--quiet", remote,
                  action="could not read origin tracking ref", missing_ok=True) is None:
        remote = ORIGIN_MAIN
    counts = client.run("git", "rev-list", "--left-right", "--count",
                        f"refs/heads/{branch}...{remote}", action="could not compare with origin")
    ahead, behind = counts.split()
    return int(ahead), int(behind), remote.removeprefix("refs/remotes/")


def worktree_list(client):
    output = client.run("git", "worktree", "list", "--porcelain", "-z",
                        action="could not list worktrees")
    for record in output.strip("\0").split("\0\0"):
        fields = dict(field.partition(" ")[::2] for field in record.split("\0"))
        branch = fields.get("branch", "").removeprefix("refs/heads/") or None
        yield {"branch": branch, "head": fields.get("HEAD"), "bare": "bare" in fields}


def changed_file_count(output):
    entries = iter(output.rstrip("\0").split("\0") if output else ())
    count = 0
    for entry in entries:
        count += 1
        if set(entry[:2]) & {"R", "C"}:
            next(entries)  # The second path in a rename or copy belongs to the same entry.
    return count


def local_status(client):
    branch = client.run("git", "symbolic-ref", "--quiet", "HEAD",
                        action="could not read current branch", missing_ok=True)
    branch = branch.strip().removeprefix("refs/heads/") if branch is not None else None
    worktrees = list(worktree_list(client))
    branches = dict.fromkeys([branch, *(tree["branch"] for tree in worktrees)])
    comparisons = {name: ahead_behind(client, name) for name in branches}
    for tree in worktrees:
        tree["ahead"], _, tree["compared_to"] = comparisons[tree["branch"]]
    ahead, behind, compared_to = comparisons[branch]
    changes = client.run("git", "--no-optional-locks", "status", "--porcelain=v1", "-z",
                         "--untracked-files=all", action="could not read local changes")
    return {"branch": branch, "ahead": ahead, "behind": behind, "compared_to": compared_to,
            "uncommitted": changed_file_count(changes), "worktrees": worktrees}


def make_report(client, repo):
    local = local_status(client)
    raw = client.run("git", "log", "-n", "50", "-z", "--no-show-signature", "--no-notes", "--no-color",
                     "--format=format:%H%x00%h%x00%s%x00%B",
                     ORIGIN_MAIN, "--", action="could not read origin/main history")
    fields = raw.split("\0")
    if not raw or len(fields) % 4:
        raise StatusError("could not read origin/main history")
    commits = list(zip(fields[::4], fields[1::4], fields[2::4], fields[3::4]))
    findings = [{"ref": "origin/main", "sha": sha} for sha, _, _, message in commits
                if has_co_author(client, message)]
    main = {"commits": [{"sha": short, "subject": subject} for _, short, subject, _ in commits[:5]],
            "checks": summarize_checks(client.check_runs(repo, commits[0][0]))}

    prs = client.gh("pr", "list", "--repo", repo, "--state", "open", "--limit", LIST_LIMIT,
                    "--json", "number,title,headRefName,isDraft,statusCheckRollup,mergeable",
                    action="could not list open PRs")
    pull_requests = []
    for pr in prs:
        number = pr["number"]
        pull_requests.append({
            "number": number, "branch": pr["headRefName"], "title": short_title(pr["title"]),
            "draft": pr["isDraft"], "mergeable": pr["mergeable"],
            "checks": summarize_checks(pr["statusCheckRollup"] or []),
        })
        for commit in client.pr_commits(repo, number):
            if has_co_author(client, commit["message"]):
                findings.append({"ref": f"PR #{number}", "sha": commit["oid"]})

    issues = {label: client.gh("issue", "list", "--repo", repo, "--state", "open",
                              "--label", f"status:{label}", "--limit", LIST_LIMIT, "--json",
                              "number,title", action=f"could not list {label} issues")
              for label in ("ready", "blocked")}
    return {"repo": repo, "local": local, "main": main, "pull_requests": pull_requests,
            "issues": {"ready": len(issues["ready"]), "blocked": len(issues["blocked"]),
                       "ready_issues": issues["ready"]}, "co_author_trailers": findings}


def single_line(text):
    return "".join(char if char.isprintable() else " " for char in text)


def short_title(title):
    title = single_line(title)
    return title if len(title) <= 60 else title[:57] + "..."


def check_text(summary):
    if not any(summary[key] for key in ("passed", "failed", "pending")):
        return "no checks"
    return "{passed} passed, {failed} failed, {pending} pending".format(**summary)


def section_rows(rows, limit):
    if len(rows) <= limit:
        return rows
    return rows[:limit - 1] + [f"... {len(rows) - limit + 1} more (use --json)"]


def format_report(report):
    local, main, prs, issues, findings = (report[key] for key in (
        "local", "main", "pull_requests", "issues", "co_author_trailers",
    ))
    branch = local["branch"] or "(detached)"
    tracking = "origin comparison unavailable"
    if local["ahead"] is not None:
        tracking = f"{local['ahead']} ahead, {local['behind']} behind {local['compared_to']}"
    lines = [f"NoinxTrace status | {report['repo']}",
             f"Local: {branch} | {tracking} | {local['uncommitted']} uncommitted files",
             f"Worktrees ({len(local['worktrees'])}):"]
    worktree_rows = []
    for tree in local["worktrees"]:
        name = tree["branch"] or ("(bare)" if tree["bare"] else f"(detached at {tree['head'][:7]})")
        ahead = "n/a" if tree["ahead"] is None else f"{tree['ahead']} vs {tree['compared_to']}"
        worktree_rows.append(f"{name} | ahead {ahead}")
    lines.extend(section_rows(worktree_rows, 6))
    lines.append(f"main (origin/main): {check_text(main['checks'])}")
    lines.extend(f"{commit['sha']} {commit['subject']}" for commit in main["commits"])
    lines.append(f"Open PRs ({len(prs)}):")
    lines.extend(section_rows([
        f"#{pr['number']} {pr['branch']} | {pr['title']} | draft: {'yes' if pr['draft'] else 'no'}"
        f" | {pr['mergeable']} | {check_text(pr['checks'])}" for pr in prs
    ], 8))
    lines.append(f"Issues: {issues['ready']} status:ready, {issues['blocked']} status:blocked")
    lines.extend(section_rows([f"#{issue['number']} {issue['title']}"
                              for issue in issues["ready_issues"]], 7))
    lines.append(f"Policy: {len(findings)} commits with Co-authored-by trailers")
    lines.extend(section_rows([f"{entry['ref']} {entry['sha']}" for entry in findings], 6))
    return "\n".join(map(single_line, lines))


def wait_for_checks(client, repo, target, interval, timeout, clock, sleep):
    deadline = clock() + timeout
    previous_head = None
    empty_polls = 0
    while (remaining := deadline - clock()) > 0:
        try:
            sha = client.head(repo, target, remaining)
            remaining = deadline - clock()
            if remaining <= 0:
                break
            runs = client.check_runs(repo, sha, timeout=remaining)
        except subprocess.TimeoutExpired:
            break
        if clock() >= deadline:
            break
        if sha != previous_head or runs:
            empty_polls = 0
        previous_head = sha
        if runs:
            summary = summarize_checks(runs)
            if not summary["pending"]:
                if summary["failed"]:
                    names = ", ".join(map(single_line, summary["failing_names"]))
                    return 1, f"FAIL: {names}"
                return 0, "PASS"
        else:
            empty_polls += 1
            if empty_polls == 3:
                return 0, "no checks"
        sleep(max(0, min(interval, deadline - clock())))
    return 3, "TIMEOUT"


def main(argv=None, runner=subprocess.run, clock=time.monotonic, sleep=time.sleep):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", metavar="OWNER/NAME", help="override repository detection")
    parser.add_argument("--json", action="store_true", help="print the full report as JSON")
    parser.add_argument("--strict", action="store_true", help="exit 2 if the policy scan finds trailers")
    parser.add_argument("--wait", metavar="PR_OR_BRANCH", help="wait for checks on a pushed head")
    parser.add_argument("--interval", type=int, default=30, help="poll seconds (minimum 10, default 30)")
    parser.add_argument("--timeout", type=int, default=1800, help="wait seconds (default 1800)")
    args = parser.parse_args(argv)
    if args.interval < 10 or args.timeout < 0:
        parser.error("--interval must be at least 10 and --timeout must be nonnegative")

    client = Client(runner)
    try:
        repo = client.repo(args.repo)
        if args.wait is not None:
            if not args.wait or any(part in {"", ".", ".."} for part in args.wait.split("/")):
                raise StatusError("--wait requires a PR number or branch name")
            code, message = wait_for_checks(client, repo, args.wait, args.interval,
                                            args.timeout, clock, sleep)
            print(message)
            return code
        report = make_report(client, repo)
        output = json.dumps(report, indent=2) if args.json else format_report(report)
    except StatusError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired:
        print("error: git or gh command timed out", file=sys.stderr)
        return 1
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, StopIteration):
        print("error: unexpected git or gh output", file=sys.stderr)
        return 1

    print(output)
    return 2 if args.strict and report["co_author_trailers"] else 0


if __name__ == "__main__":
    sys.exit(main())
