"""Create datasets and run offline regressions on the local stack."""

import argparse
import json
import re
import secrets
import stat
import sys
from collections.abc import Sequence
from pathlib import Path
from uuid import UUID

from local_api import (
    DEFAULT_URL,
    ApiError,
    CommandError,
    LocalApi,
    api_target,
    signed_in,
)

OK, FAILED, UNKNOWN = 0, 1, 50
# The request body limit of the dataset and run routes.
MAX_FILE = 256 * 1024
IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9._~-]{8,128}")
STATES = ("queued", "running", "completed", "error", "cancelled")


class UnknownOutcome(CommandError):
    """A write may or may not have happened."""


def parse_id(value: object, name: str) -> str:
    if isinstance(value, str):
        try:
            if value == str(UUID(value)):
                return value
        except ValueError:
            pass
    raise CommandError(f"Expected {name} as a lowercase UUID with hyphens.")


def _unique(pairs: list[tuple[str, object]]) -> dict:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate member name")
    return value


def _not_json(_: str) -> None:
    raise ValueError("not a JSON number")


def read_json(path: Path) -> tuple[bytes, dict]:
    """Return a bounded UTF-8 JSON object file, as bytes and as decoded."""
    try:
        # Opening a pipe would block, so look before opening.
        if not stat.S_ISREG(path.stat().st_mode):
            raise CommandError("Use a regular file.")
        with path.open("rb") as stream:
            raw = stream.read(MAX_FILE + 1)
    except OSError:
        raise CommandError("Could not read the file.") from None
    if len(raw) > MAX_FILE:
        raise CommandError("The file exceeds 256 KiB.")
    # Windows editors may write a byte order mark, which the API rejects.
    raw = raw.removeprefix(b"\xef\xbb\xbf")
    try:
        value = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_not_json
        )
    except (ValueError, RecursionError):
        raise CommandError("The file is not strict UTF-8 JSON.") from None
    if not isinstance(value, dict):
        raise CommandError("The file must hold one JSON object.")
    return raw, value


def response_id(payload: dict, field: str) -> str:
    try:
        return parse_id(payload.get(field), field)
    except CommandError:
        raise CommandError("The API did not return a usable identifier.") from None


def write(
    api: LocalApi,
    path: str,
    expected: int,
    payload: dict | bytes,
    *,
    unknown: str,
    headers: dict[str, str] | None = None,
) -> dict:
    """Send one write and tell a refusal apart from a lost answer."""
    try:
        return api.request("POST", path, expected, payload, headers=headers)
    except ApiError as error:
        # A 503 with Retry-After is refused before anything is stored.
        if error.status >= 500 and not (error.status == 503 and error.retryable):
            raise UnknownOutcome(unknown) from None
        raise
    except (CommandError, KeyboardInterrupt):
        raise UnknownOutcome(unknown) from None


def explain(error: ApiError, reasons: dict[int, str]) -> str:
    reason = reasons.get(error.status)
    return f"{error} {reason}" if reason else str(error)


NO_ACCESS = (
    "The project, dataset or revision was not found, or your account is not an "
    "operator or admin of the project."
)


def create_dataset(api: LocalApi, args: argparse.Namespace) -> int:
    try:
        created = write(
            api,
            f"/v1/datasets?project_id={args.project}",
            201,
            {"name": args.name},
            unknown=(
                "Dataset creation outcome is unknown. Running the command again "
                "may create a second dataset."
            ),
        )
    except ApiError as error:
        raise CommandError(
            explain(
                error,
                {
                    400: "Use a printable name of 1 to 128 characters.",
                    404: NO_ACCESS,
                    429: "The project may hold its 100 datasets, or try again shortly.",
                },
            )
        ) from None
    print(f"Dataset: {response_id(created, 'dataset_id')}")
    return OK


def add_revision(api: LocalApi, args: argparse.Namespace) -> int:
    try:
        created = write(
            api,
            f"/v1/datasets/{args.dataset}/revisions?project_id={args.project}",
            201,
            args.body,
            unknown=(
                "Revision creation outcome is unknown. A repeat that returns HTTP "
                "409 means the version was stored. Set a higher version to get a "
                "revision ID."
            ),
        )
    except ApiError as error:
        raise CommandError(
            explain(
                error,
                {
                    400: "Check the case fields and limits of a dataset revision.",
                    404: NO_ACCESS,
                    409: "This version exists. Set a higher version in the file.",
                    413: "The revision is too large.",
                    429: "The project may hold its 1,000 revisions, or try again shortly.",
                },
            )
        ) from None
    print(f"Revision: {response_id(created, 'revision_id')}")
    return OK


def run_body(args: argparse.Namespace) -> bytes:
    """Fill the run file with the IDs given as flags."""
    _, body = read_json(args.file)
    for flag, field in (
        ("dataset", "dataset_id"),
        ("revision", "revision_id"),
        ("baseline", "baseline_run_id"),
    ):
        value = getattr(args, flag)
        if value is not None:
            body[field] = parse_id(value, f"--{flag}")
        if flag != "baseline" and field not in body:
            raise CommandError(f"Add --{flag}, or {field} to the run file.")
    try:
        return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    except (ValueError, RecursionError):
        raise CommandError("The file is not strict UTF-8 JSON.") from None


def run_state(payload: dict) -> str:
    state = payload.get("state")
    if state not in STATES:
        raise CommandError("The API did not return a usable run.")
    return state


def conflict_causes(args: argparse.Namespace) -> str:
    # The API answers every conflict alike, so name what this request allows.
    causes = ["the project has no USD job budget (see set-budget)"]
    if b'"baseline_run_id"' in args.body:
        causes.append(
            "the baseline is not a passed run of this revision with these evaluators"
        )
    if args.idempotency_key is not None:
        causes.append("the idempotency key was used with a different request")
    return f"Possible causes: {'; '.join(causes)}."


def submit_run(api: LocalApi, args: argparse.Namespace) -> int:
    key = args.idempotency_key or secrets.token_hex(16)
    unknown = (
        "The run submission outcome is unknown. Repeat the same command and file "
        f"with --idempotency-key {key} to get the same run without a duplicate."
    )
    try:
        run = write(
            api,
            f"/v1/eval-runs?project_id={args.project}",
            202,
            args.body,
            unknown=unknown,
            headers={"Idempotency-Key": key},
        )
    except ApiError as error:
        raise CommandError(
            explain(
                error,
                {
                    400: (
                        "Check the evaluators, the output positions and that no "
                        "output looks like a credential."
                    ),
                    404: NO_ACCESS,
                    409: conflict_causes(args),
                    413: "The run is too large.",
                    429: "Runs are at a limit or busy. Wait and try again.",
                },
            )
        ) from None
    try:
        run_id = response_id(run, "eval_run_id")
        state = run_state(run)
    except CommandError:
        raise UnknownOutcome(unknown) from None
    print(f"Run: {run_id}\nState: {state}")
    return OK


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(
        description=(
            "Create datasets and run offline regressions on the local stack. "
            "Requires an interactive terminal."
        )
    )
    commands = cli.add_subparsers(dest="command", required=True)
    subs = {}
    for command, summary in (
        ("create-dataset", "create an empty dataset"),
        ("add-revision", "store the cases of a dataset version"),
        ("run", "submit an offline regression run"),
    ):
        sub = subs[command] = commands.add_parser(command, help=summary)
        sub.add_argument(
            "--api-url", default=DEFAULT_URL, help=f"local API (default: {DEFAULT_URL})"
        )
        sub.add_argument("--project", required=True, help="project UUID")
    subs["create-dataset"].add_argument("--name", required=True, help="dataset name")
    revision = subs["add-revision"]
    revision.add_argument("--dataset", required=True, help="dataset UUID")
    revision.add_argument(
        "--file", required=True, type=Path, help="JSON file with version and cases"
    )
    run = subs["run"]
    run.add_argument(
        "--file",
        required=True,
        type=Path,
        help="JSON file with candidate, evaluators and optional thresholds",
    )
    run.add_argument("--dataset", help="dataset UUID")
    run.add_argument("--revision", help="revision UUID")
    run.add_argument("--baseline", help="passed run UUID to compare with")
    run.add_argument(
        "--idempotency-key", help="key of an earlier submission with an unknown outcome"
    )
    return cli


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        api = LocalApi(api_target(args.api_url))
        # Everything local is checked before asking for a password.
        args.project = parse_id(args.project, "--project")
        if args.command == "add-revision":
            args.dataset = parse_id(args.dataset, "--dataset")
            args.body, _ = read_json(args.file)
        if args.command == "run":
            key = args.idempotency_key
            if key is not None and not IDEMPOTENCY_KEY.fullmatch(key):
                raise CommandError("Use an idempotency key printed by this command.")
            args.body = run_body(args)
        action = {
            "create-dataset": create_dataset,
            "add-revision": add_revision,
            "run": submit_run,
        }[args.command]
        with signed_in(api):
            return action(api, args)
    except UnknownOutcome as error:
        print(error, file=sys.stderr)
        return UNKNOWN
    except CommandError as error:
        print(error, file=sys.stderr)
        return FAILED
    except (EOFError, KeyboardInterrupt):
        print("Cancelled.", file=sys.stderr)
        return FAILED


if __name__ == "__main__":
    raise SystemExit(main())
