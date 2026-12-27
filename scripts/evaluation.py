"""Create datasets and run offline regressions on the local stack."""

import argparse
import sys
from collections.abc import Sequence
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


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(
        description=(
            "Create datasets and run offline regressions on the local stack. "
            "Requires an interactive terminal."
        )
    )
    commands = cli.add_subparsers(dest="command", required=True)
    subs = {}
    for command, summary in (("create-dataset", "create an empty dataset"),):
        sub = subs[command] = commands.add_parser(command, help=summary)
        sub.add_argument(
            "--api-url", default=DEFAULT_URL, help=f"local API (default: {DEFAULT_URL})"
        )
        sub.add_argument("--project", required=True, help="project UUID")
    subs["create-dataset"].add_argument("--name", required=True, help="dataset name")
    return cli


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        api = LocalApi(api_target(args.api_url))
        # Everything local is checked before asking for a password.
        args.project = parse_id(args.project, "--project")
        with signed_in(api):
            return create_dataset(api, args)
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
