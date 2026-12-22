"""Host-side commands: ``bootstrap``, ``set-password``, ``set-search`` and ``regress``.

Run them as ``py -m app.cli <command>``.

Run them with ``NOINXTRACE_DATABASE_URL`` set to the schema owner, on the host.
The password is typed at a hidden prompt or generated and printed once to the
terminal. It never appears in arguments, the environment, files or logs.
``set-search`` switches the opt-in text projection of one project.
``regress`` runs one queued regression run offline and reports it by exit status:
0 passed, 10 regressed, 20 infrastructure error, 30 cancelled, 40 still pending.
Usage errors exit 2 and any other failure exits 1. It never calls a provider.
"""

import argparse
import asyncio
import getpass
import sys
from collections.abc import Sequence
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from app.core.bootstrap import (
    BootstrapError,
    create_first_administrator,
    generate_password,
    set_password,
)
from app.core.passwords import PasswordPolicyError, PasswordService
from app.core.settings import SettingsError, load_password_settings
from app.db.session import create_database_engine, create_session_factory
from app.evaluation.cli import add_regress_command, run_regress
from app.ingest.search_text import set_search_enabled


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    boot = commands.add_parser("bootstrap", help="create the first administrator")
    boot.add_argument("--username", required=True)
    boot.add_argument("--project-name", required=True)
    boot.add_argument("--generate-password", action="store_true")
    reset = commands.add_parser("set-password", help="replace a password")
    reset.add_argument("--username", required=True)
    reset.add_argument("--generate-password", action="store_true")
    search = commands.add_parser(
        "set-search",
        help="enable or disable the prompt and response text search of a project",
    )
    search.add_argument("--project-id", required=True)
    switch = search.add_mutually_exclusive_group(required=True)
    switch.add_argument("--enable", dest="enabled", action="store_const", const=True)
    switch.add_argument("--disable", dest="enabled", action="store_const", const=False)
    add_regress_command(commands)
    return parser


def _read_password(generate: bool) -> tuple[str, bool]:
    if generate:
        return generate_password(), True
    first = getpass.getpass("Password: ")
    if first != getpass.getpass("Repeat password: "):
        raise BootstrapError("The passwords differ")
    return first, False


def _stdout_is_interactive() -> bool:
    return sys.stdout.isatty()


async def _run(args: argparse.Namespace, password: str, generated: bool) -> None:
    passwords = PasswordService(load_password_settings())
    engine = create_database_engine()
    factory = create_session_factory(engine)
    try:
        if args.command == "bootstrap":
            await create_first_administrator(
                factory,
                passwords,
                username=args.username,
                password=password,
                project_name=args.project_name,
            )
            print(f"Created administrator {args.username.strip().lower()}.")
        else:
            await set_password(
                factory, passwords, username=args.username, password=password
            )
            print("Password replaced and every session of that account ended.")
        if generated:
            print(f"Password (shown once, store it now): {password}")
    finally:
        await engine.dispose()


async def _run_search(args: argparse.Namespace) -> None:
    try:
        project_id = UUID(args.project_id)
    except ValueError:
        raise BootstrapError("The project ID is not a UUID") from None
    engine = create_database_engine()
    try:
        found = await set_search_enabled(
            create_session_factory(engine), project_id, args.enabled
        )
    finally:
        await engine.dispose()
    if not found:
        raise BootstrapError("No such project")
    if args.enabled:
        print(
            "Search enabled. Prompt and response text captured from now on is "
            "stored in plaintext for search."
        )
    else:
        print("Search disabled and every stored search text row deleted.")


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if getattr(args, "generate_password", False) and not _stdout_is_interactive():
        print(
            "error: --generate-password requires an interactive terminal on stdout. "
            "Rerun in an interactive terminal or omit --generate-password to type a password.",
            file=sys.stderr,
        )
        return 1

    password = None
    try:
        if args.command == "regress":
            return run_regress(args)
        if args.command == "set-search":
            asyncio.run(_run_search(args))
        else:
            password, generated = _read_password(args.generate_password)
            asyncio.run(_run(args, password, generated))
    except (BootstrapError, PasswordPolicyError, SettingsError, RuntimeError) as error:
        message = str(error)
        if password and password in message:
            message = "password operation failed"
    except (OSError, SQLAlchemyError) as error:
        # Only the type: driver messages can include connection details.
        message = f"database unavailable ({type(error).__name__})"
    except Exception:  # noqa: BLE001
        # Unexpected errors may contain credentials in their messages.
        message = "password operation failed"
    else:
        return 0

    print(f"error: {message}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
