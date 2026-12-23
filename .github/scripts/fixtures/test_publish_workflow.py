"""Check the text of the release workflow. Nothing here runs a workflow.

These tests show what the checked-in file says: which events start it and which
synthetic event contexts satisfy the publish condition. They do not show that
GitHub enforces the environment or that PyPI trusts only this workflow. A copy
of the workflow changed in a tag or branch is outside what they can prove.
"""

import re
import runpy
import unittest
from pathlib import Path

GITHUB = Path(__file__).resolve().parents[2]
SOURCE = (GITHUB / "workflows/publish-pypi.yml").read_text(encoding="utf-8")
POLICY = runpy.run_path(str(GITHUB / "scripts/check_workflows.py"))
mapping, block_mapping = POLICY["mapping"], POLICY["block_mapping"]
sequence, events = POLICY["sequence"], POLICY["events"]

RELEASE = {
    "github.repository": "lsaldanach/NoinxTrace",
    "github.event_name": "release",
    "github.event.action": "published",
    "github.event.release.prerelease": False,
    "github.ref": "refs/tags/v0.1.0",
}


def text(field):
    """The value of a scalar or block scalar field."""
    value = field.value.strip()
    if value in {"|", ">", ">-", "|-"}:
        value = " ".join(line.text for line in field.children)
    return value


def parse(source):
    lines = []
    for number, raw in enumerate(source.split("\n"), 1):
        body = raw.rstrip().lstrip(" ")
        if body and not body.startswith("#"):
            lines.append(POLICY["Line"](number, len(raw) - len(raw.lstrip(" ")), body))
    return mapping(lines)


def script_lines(field):
    """Lines of a run value, whether it is a block or written on one line."""
    if field.value.strip().startswith(("|", ">")):
        return [line.text for line in field.children]
    return [field.value]


def steps(job):
    return [mapping(step) for _, step in sequence(job["steps"])]


def allows(expression, context):
    """Evaluate the small subset the publish condition may use.

    Anything else, including ``||``, ``!`` and status functions, is an error.
    A missing value compares equal to ``false``, as it does in Actions.
    """
    results = []
    for clause in expression.split("&&"):
        clause = clause.strip()
        if match := re.fullmatch(r"([\w.]+) == '([^'|&]*)'", clause):
            results.append(context.get(match[1]) == match[2])
        elif match := re.fullmatch(r"([\w.]+) == false", clause):
            results.append(context.get(match[1]) in (None, False))
        elif match := re.fullmatch(r"startsWith\(([\w.]+), '([^'|&]*)'\)", clause):
            results.append(str(context.get(match[1], "")).startswith(match[2]))
        else:
            raise ValueError(f"unsupported clause: {clause}")
    return all(results)


# The whole job that holds the publishing token. Change both on purpose.
PUBLISH_JOB = r"""  publish:
    needs: [build, verify]
    # Every clause is required. The environment and the PyPI trusted publisher
    # are the controls that a changed copy of this file cannot remove.
    if: >-
      github.repository == 'lsaldanach/NoinxTrace' &&
      github.event_name == 'release' &&
      github.event.action == 'published' &&
      github.event.release.prerelease == false &&
      startsWith(github.ref, 'refs/tags/v')
    runs-on: ubuntu-24.04
    timeout-minutes: 10
    environment:
      name: pypi
      url: https://pypi.org/p/noinxtrace
    permissions:
      id-token: write
    steps:
      # No checkout: this job never runs code from the repository.
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
        with:
          name: sdk-release
          path: release
      - name: Verify digests
        env:
          EXPECTED_SHA256SUMS: ${{ needs.build.outputs.sha256sums }}
        run: |
          cd release/dist
          printf '%s\n' "$EXPECTED_SHA256SUMS" > ../expected
          test "$(wc -l < ../expected)" -eq 2
          test "$(find . -mindepth 1 | wc -l)" -eq 2
          sha256sum --check --strict ../expected
      - uses: pypa/gh-action-pypi-publish@7245906fb61fa33a13554f9d5fb856fe61758086 # v1.14.3
        with:
          packages-dir: release/dist
"""

# The commands the other jobs must run, as (step condition, script).
BUILD_COMMANDS = [
    (
        "github.event_name == 'release'",
        'git merge-base --is-ancestor "$GITHUB_SHA" refs/remotes/origin/main',
    ),
    ("", "uv build packages/sdk --out-dir release/dist"),
    (
        "",
        (
            'tag_args=() if [[ "$GITHUB_EVENT_NAME" == release ]]; then '
            'tag_args=(--tag "$GITHUB_REF_NAME") fi '
            "python3 -B scripts/check_distribution.py release/dist \\ "
            '--digests release/SHA256SUMS "${tag_args[@]}"'
        ),
    ),
    (
        "",
        (
            "{ echo 'sha256sums<<END_OF_SUMS' cat release/SHA256SUMS "
            "echo 'END_OF_SUMS' } >> \"$GITHUB_OUTPUT\""
        ),
    ),
]
VERIFY_COMMANDS = [
    (
        "",
        (
            "cd release/dist printf '%s\\n' \"$EXPECTED_SHA256SUMS\" > ../expected "
            'test "$(wc -l < ../expected)" -eq 2 '
            'test "$(find . -mindepth 1 | wc -l)" -eq 2 '
            "sha256sum --check --strict ../expected"
        ),
    ),
    (
        "",
        (
            "for artifact in release/dist/*.whl release/dist/*.tar.gz; do "
            'environment="$(mktemp -d)" '
            'uv venv --python "$PYTHON_VERSION" "$environment" '
            'uv pip install --no-cache --python "$environment/bin/python" "$artifact" '
            '"$environment/bin/python" -I -B scripts/smoke_distribution.py done'
        ),
    ),
]
STEP_KEYS = {"name", "id", "if", "uses", "with", "env", "run"}
# Anything else on these jobs (continue-on-error, defaults, container) is refused.
JOB_KEYS = {
    "build": {"runs-on", "timeout-minutes", "outputs", "steps"},
    "verify": {"needs", "runs-on", "timeout-minutes", "strategy", "steps"},
}
GROUP = "publish-pypi-${{ github.event_name }}-${{ github.ref }}"

BLOCKED = {
    "pull request from a fork": {
        "github.event_name": "pull_request",
        "github.event.action": "opened",
        "github.event.release.prerelease": None,
        "github.ref": "refs/pull/7/merge",
    },
    "release in a fork repository": {"github.repository": "someone/NoinxTrace"},
    "branch ref": {"github.ref": "refs/heads/main"},
    "other tag": {"github.ref": "refs/tags/nightly"},
    "prerelease": {"github.event.release.prerelease": True},
    "edited release": {"github.event.action": "edited"},
    "dry run on a branch": {
        "github.event_name": "workflow_dispatch",
        "github.event.action": None,
        "github.event.release.prerelease": None,
        "github.ref": "refs/heads/main",
    },
    "dry run on a release tag": {
        "github.event_name": "workflow_dispatch",
        "github.event.action": None,
        "github.event.release.prerelease": None,
    },
}


def violations(source):
    """Return the release rules that the workflow text breaks."""
    found = []

    def require(condition, rule):
        if not condition:
            found.append(rule)

    require(POLICY["check_workflow"](source) == [], "repository workflow policy")
    workflow = parse(source)
    require(
        set(workflow) == {"name", "on", "permissions", "concurrency", "jobs"},
        "top-level keys",
    )
    require(
        source.endswith("\n" + PUBLISH_JOB) and source.count("\n  publish:\n") == 1,
        "publish job form",
    )
    triggers = block_mapping(workflow["on"])
    require(set(triggers) == {"release", "workflow_dispatch"}, "triggers")
    release = triggers.get("release")
    require(
        release is not None
        and text(mapping(release.children)["types"]) == "[published]",
        "release types",
    )
    require(
        {
            name: text(entry)
            for name, entry in block_mapping(workflow["permissions"]).items()
        }
        == {"contents": "read"},
        "default permissions",
    )
    concurrency = block_mapping(workflow["concurrency"])
    require(text(concurrency["cancel-in-progress"]) == "false", "no cancellation")
    require(text(concurrency["group"]) == GROUP, "concurrency group")

    jobs = {
        name: block_mapping(job)
        for name, job in block_mapping(workflow["jobs"]).items()
    }
    require(set(jobs) == {"build", "verify", "publish"}, "jobs")
    builds = 0
    for name, job in jobs.items():
        if name != "publish":
            require(
                "permissions" not in job and "environment" not in job,
                f"{name} privileges",
            )
        for step in steps(job):
            require(set(step) <= STEP_KEYS, f"{name}: step keys")
            if "run" in step:
                script = text(step["run"])
                builds += len(re.findall(r"\buv build\b", script))
                require("${{" not in script, f"{name}: expression inside run")
    require(builds == 1, "exactly one build")
    for name, commands in (("build", BUILD_COMMANDS), ("verify", VERIFY_COMMANDS)):
        found_commands = [
            (text(step["if"]) if "if" in step else "", text(step["run"]))
            for step in steps(jobs[name])
            if "run" in step
        ]
        require(found_commands == commands, f"{name} commands")
        require(set(jobs[name]) == JOB_KEYS[name], f"{name} job keys")

    publish = jobs["publish"]
    require(
        text(publish["needs"]) == "[build, verify]", "publish needs build and verify"
    )
    require(
        {
            name: text(entry)
            for name, entry in block_mapping(publish["permissions"]).items()
        }
        == {"id-token": "write"},
        "publish permissions",
    )
    require(
        text(block_mapping(publish["environment"])["name"]) == "pypi", "environment"
    )
    actions = [
        text(step["uses"]).split("@")[0] for step in steps(publish) if "uses" in step
    ]
    require(
        actions == ["actions/download-artifact", "pypa/gh-action-pypi-publish"],
        "publish actions",
    )
    scripts = [step["run"] for step in steps(publish) if "run" in step]
    commands = {line.split()[0] for script in scripts for line in script_lines(script)}
    require(commands <= {"cd", "printf", "test", "sha256sum"}, "publish runs no code")
    order = ["run" if "run" in step else "uses" for step in steps(publish)]
    require(order == ["uses", "run", "uses"], "digests are verified before publishing")
    require(
        any("sha256sum --check --strict" in text(script) for script in scripts),
        "publish digest check",
    )

    condition = text(publish["if"]) if "if" in publish else ""
    try:
        require(allows(condition, RELEASE), "a final release must be able to publish")
        for case, change in BLOCKED.items():
            require(not allows(condition, RELEASE | change), f"reaches publish: {case}")
    except ValueError:
        found.append("unsupported publish condition")
    return found


class PublishWorkflowTests(unittest.TestCase):
    def test_checked_in_workflow_follows_the_release_rules(self):
        self.assertEqual(violations(SOURCE), [])

    def check_mutations(self, mutations, part):
        """Each copy must be caught by the named rule, not by a parse error."""
        start = SOURCE.index("\n  publish:\n")
        for case, (old, new, rule) in mutations.items():
            with self.subTest(case=case):
                if part == "publish":
                    head, tail = SOURCE[:start], SOURCE[start:]
                    self.assertIn(old, tail)
                    changed = head + tail.replace(old, new, 1)
                else:
                    self.assertIn(old, SOURCE)
                    changed = SOURCE.replace(old, new, 1)
                self.assertIn(rule, violations(changed))

    def test_weakened_triggers_and_conditions_are_detected(self):
        dispatch = "  workflow_dispatch:\n"
        self.check_mutations(
            {
                "pull request trigger": (
                    dispatch,
                    dispatch + "  pull_request:\n",
                    "triggers",
                ),
                "privileged trigger": (
                    dispatch,
                    dispatch + "  pull_request_target:\n",
                    "repository workflow policy",
                ),
                "prerelease allowed": (
                    "      github.event.release.prerelease == false &&\n",
                    "",
                    "reaches publish: prerelease",
                ),
                "dry run allowed": (
                    (
                        "      github.event_name == 'release' &&\n"
                        "      github.event.action == 'published' &&\n"
                    ),
                    "",
                    "reaches publish: dry run on a release tag",
                ),
                "event clause removed": (
                    "      github.event_name == 'release' &&\n",
                    "",
                    "publish job form",
                ),
                "any repository": (
                    "      github.repository == 'lsaldanach/NoinxTrace' &&\n",
                    "",
                    "reaches publish: release in a fork repository",
                ),
                "any ref": (
                    " &&\n      startsWith(github.ref, 'refs/tags/v')",
                    "",
                    "reaches publish: branch ref",
                ),
                "alternative path": (
                    "refs/tags/v')",
                    "refs/tags/v') || always()",
                    "unsupported publish condition",
                ),
                "cancellation": (
                    "cancel-in-progress: false",
                    "cancel-in-progress: true",
                    "no cancellation",
                ),
                "shared group": ("-${{ github.ref }}", "", "concurrency group"),
                "workflow env": (
                    "\njobs:\n",
                    "\nenv:\n  BASH_ENV: x\n\njobs:\n",
                    "top-level keys",
                ),
                "workflow defaults": (
                    "\njobs:\n",
                    "\ndefaults:\n  run:\n    shell: sh\n\njobs:\n",
                    "top-level keys",
                ),
            },
            "workflow",
        )

    def test_weakened_build_and_verify_are_detected(self):
        self.check_mutations(
            {
                "no inspection": (
                    "python3 -B scripts/check_distribution.py release/dist",
                    "true",
                    "build commands",
                ),
                "no tag check": (
                    'tag_args=(--tag "$GITHUB_REF_NAME")',
                    "tag_args=()",
                    "build commands",
                ),
                "no main check": (
                    (
                        'git merge-base --is-ancestor "$GITHUB_SHA" '
                        "refs/remotes/origin/main"
                    ),
                    "true",
                    "build commands",
                ),
                "no smoke test": (
                    '"$environment/bin/python" -I -B scripts/smoke_distribution.py',
                    "true",
                    "verify commands",
                ),
                "ignored digests": (
                    "--strict ../expected",
                    "--strict ../expected || true",
                    "verify commands",
                ),
                "ignored failure": (
                    "      - name: Verify digests\n",
                    "      - name: Verify digests\n        continue-on-error: true\n",
                    "verify: step keys",
                ),
                "replaced shell": (
                    "        run: uv build",
                    "        shell: cat {0}\n        run: uv build",
                    "build: step keys",
                ),
                "tolerated job failure": (
                    "  verify:\n",
                    "  verify:\n    continue-on-error: true\n",
                    "verify job keys",
                ),
                "token in build": (
                    "  build:\n",
                    "  build:\n    permissions:\n      id-token: write\n",
                    "build privileges",
                ),
                "expression in run": (
                    '"$GITHUB_REF_NAME"',
                    '"${{ github.event.release.tag_name }}"',
                    "build: expression inside run",
                ),
                "second build": (
                    "run: uv build",
                    "run: uv build && uv build",
                    "exactly one build",
                ),
            },
            "workflow",
        )

    def test_weakened_publish_jobs_are_detected(self):
        verify = "      - name: Verify digests\n"
        runner = "    runs-on: ubuntu-24.04\n"
        directory = "          packages-dir: release/dist\n"
        form = "publish job form"
        self.check_mutations(
            {
                "no environment": (
                    "      name: pypi\n",
                    "      name: x\n",
                    "environment",
                ),
                "checkout": (
                    "      # No checkout: this job never runs code from the repository.\n",
                    (
                        "      - uses: actions/checkout@"
                        "3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
                    ),
                    "publish actions",
                ),
                "ignored digests": (
                    "--strict ../expected",
                    "--strict ../expected || true",
                    form,
                ),
                "one-line script": (
                    "      - uses: pypa/",
                    (
                        "      - run: python3 x.py # sha256sum --check --strict\n"
                        "      - uses: pypa/"
                    ),
                    "publish runs no code",
                ),
                "other directory": (directory, "          packages-dir: .\n", form),
                "extra input": (
                    directory,
                    directory + "          skip-existing: true\n",
                    form,
                ),
                "step env": (verify, verify + "        if: false\n", form),
                "extra env": (
                    "        env:\n",
                    "        env:\n          BASH_ENV: release/dist/x\n",
                    form,
                ),
                "step shell": (verify, verify + "        shell: cat {0}\n", form),
                "job defaults": (
                    runner,
                    runner + "    defaults:\n      run:\n        shell: sh\n",
                    form,
                ),
                "container": (runner, runner + "    container: example\n", form),
                "other runner": (runner, "    runs-on: self-hosted\n", form),
                "unpinned action": (
                    "@7245906fb61fa33a13554f9d5fb856fe61758086",
                    "@release/v1",
                    "repository workflow policy",
                ),
            },
            "publish",
        )


if __name__ == "__main__":
    unittest.main()
