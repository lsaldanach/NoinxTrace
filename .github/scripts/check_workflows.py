"""Check Actions policy in the block-style YAML used by this repository."""

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

KEY = re.compile(r"""(['"]?)([A-Za-z0-9_-]+)\1:(?=\s|$)\s*(.*)""")
EVENT = re.compile(r"""(['"]?)([A-Za-z_]+)\1""")
LINE_SEPARATOR = re.compile(r"\r(?!\n)|[\x85\u2028\u2029]")
PIN = re.compile(
    r"""(['\"]?)[\w.-]+/[\w.-]+(?:/[\w./-]+)?@[0-9a-fA-F]{40}\1"""
    r"""[ \t]+#[ \t]+v?\d+(?:\.\d+)*(?:[-+][\w.-]+)?""",
    re.ASCII,
)


class Line(NamedTuple):
    number: int
    indent: int
    text: str


@dataclass
class Field:
    number: int
    value: str
    children: list[Line]


class PolicyError(ValueError):
    def __init__(self, number, message):
        super().__init__(message)
        self.number = number


def without_comment(value):
    return re.split(r"(?<!\S)#", value, maxsplit=1)[0].strip()


def blocks(lines):
    """Group a line with its more-indented children."""
    if not lines:
        return
    indent = lines[0].indent
    starts = []
    for index, line in enumerate(lines):
        if line.indent < indent:
            raise PolicyError(line.number, "inconsistent indentation")
        if line.indent == indent:
            starts.append(index)
    for start, end in zip(starts, starts[1:] + [len(lines)]):
        yield lines[start], lines[start + 1 : end]


def mapping(lines):
    fields = {}
    for line, children in blocks(lines):
        match = KEY.fullmatch(line.text)
        if not match:
            raise PolicyError(
                line.number, "expected a plain or quoted block mapping key"
            )
        key = match[2].lower()
        if key in fields:
            raise PolicyError(line.number, "duplicate mapping key")
        fields[key] = Field(line.number, match[3], children)
    return fields


def block_mapping(field):
    if without_comment(field.value) or not field.children:
        raise PolicyError(field.number, "expected a block mapping")
    return mapping(field.children)


def sequence(field):
    if without_comment(field.value) or not field.children:
        raise PolicyError(field.number, "expected a block sequence")
    for line, children in blocks(field.children):
        if line.text == "-":
            yield line.number, children
            continue
        marker = re.match(r"- +", line.text)
        if not marker:
            raise PolicyError(line.number, "expected a block sequence item")
        offset = marker.end()
        first = Line(line.number, line.indent + offset, line.text[offset:])
        yield line.number, [first, *children]


def events(field):
    value = without_comment(field.value)
    if value and field.children:
        raise PolicyError(field.number, "expected events on one line or in a block")
    if not value and field.children and field.children[0].text.startswith("-"):
        for number, item in sequence(field):
            if len(item) != 1 or not (
                match := EVENT.fullmatch(without_comment(item[0].text))
            ):
                raise PolicyError(number, "expected a single event name")
            yield match[2].lower(), number
    elif not value:
        for event, entry in block_mapping(field).items():
            yield event, entry.number
    else:
        items = (
            value[1:-1].split(",")
            if value.startswith("[") and value.endswith("]")
            else [value]
        )
        for item in items:
            match = EVENT.fullmatch(item.strip())
            if not match:
                raise PolicyError(
                    field.number, "expected an event name or inline event list"
                )
            yield match[2].lower(), field.number


def check_permissions(field, *, allow_write):
    if without_comment(field.value) == "{}" and not field.children:
        return
    for entry in block_mapping(field).values():
        value = without_comment(entry.value)
        if entry.children or value not in {"read", "write", "none"}:
            raise PolicyError(
                entry.number, "expected read, write or none in permissions"
            )
        if value == "write" and not allow_write:
            raise PolicyError(
                entry.number, "write permissions must be declared at job level"
            )


def check_pin(field, findings):
    if field.children or not PIN.fullmatch(field.value):
        findings.append(
            (field.number, "uses must pin a full commit SHA with a version comment")
        )


def check_workflow(source):
    if separator := LINE_SEPARATOR.search(source):
        return [
            (source.count("\n", 0, separator.start()) + 1, "unsupported line separator")
        ]
    findings = []
    try:
        lines = []
        for number, raw in enumerate(source.split("\n"), 1):
            body = raw.rstrip().lstrip(" ")
            if body and not body.startswith("#"):
                lines.append(Line(number, len(raw) - len(raw.lstrip(" ")), body))
        if lines and lines[0].indent:
            raise PolicyError(
                lines[0].number, "expected an unindented workflow mapping"
            )
        workflow = mapping(lines)
        if "on" not in workflow or "jobs" not in workflow:
            raise PolicyError(1, "expected on and jobs fields")
        for event, number in events(workflow["on"]):
            if event in {"pull_request_target", "workflow_run"}:
                findings.append((number, f"{event} is forbidden"))

        workflow_permissions = workflow.get("permissions")
        if workflow_permissions is not None:
            check_permissions(workflow_permissions, allow_write=False)
        jobs = block_mapping(workflow["jobs"])
        missing_permissions = []
        for job in jobs.values():
            fields = block_mapping(job)
            if "permissions" in fields:
                check_permissions(fields["permissions"], allow_write=True)
            elif workflow_permissions is None:
                missing_permissions.append(job.number)
            if "uses" in fields:
                check_pin(fields["uses"], findings)
            if "steps" in fields:
                for number, step in sequence(fields["steps"]):
                    if not step:
                        raise PolicyError(number, "expected a step mapping")
                    uses = mapping(step).get("uses")
                    if uses is not None:
                        check_pin(uses, findings)
        if len(missing_permissions) == len(jobs):
            findings.append((1, "missing permissions block"))
        else:
            for number in missing_permissions:
                findings.append(
                    (number, "job must declare or inherit a permissions block")
                )
    except PolicyError as error:
        findings.append((error.number, str(error)))
    return sorted(findings)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "directory", type=Path, help="directory containing workflow YAML files"
    )
    directory = parser.parse_args().directory
    files = sorted([*directory.glob("*.yml"), *directory.glob("*.yaml")])
    if not files:
        print("No workflow YAML files found.", file=sys.stderr)
        return 1

    failures = 0
    for path in files:
        try:
            if path.is_symlink():
                findings = [(1, "workflow must not be a symlink")]
            else:
                findings = check_workflow(path.read_bytes().decode("utf-8-sig"))
        except (OSError, UnicodeError):
            findings = [(1, "unable to read workflow as UTF-8")]
        label = path.as_posix().replace("\r", r"\r").replace("\n", r"\n")
        for number, message in findings:
            print(f"{label}:{number}: {message}", file=sys.stderr)
        failures += len(findings)
    print(f"Checked {len(files)} workflow(s), {failures} finding(s).")
    return int(failures > 0)


if __name__ == "__main__":
    raise SystemExit(main())
