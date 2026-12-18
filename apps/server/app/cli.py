"""Host-side commands: ``py -m app.cli bootstrap`` and ``py -m app.cli set-password``.

Run them with ``NOINXTRACE_DATABASE_URL`` set to the schema owner, on the host.
The password is typed at a hidden prompt or generated and printed once to the
terminal. It never appears in arguments, the environment, files or logs.
"""

import argparse
import asyncio
import getpass
import sys
from collections.abc import Sequence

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
    return parser


def _read_password(generate: bool) -> tuple[str, bool]:
    if generate:
        return generate_password(), True
    first = getpass.getpass("Password: ")
    if first != getpass.getpass("Repeat password: "):
        raise BootstrapError("The passwords differ")
    return first, False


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


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        password, generated = _read_password(args.generate_password)
        asyncio.run(_run(args, password, generated))
    except (BootstrapError, PasswordPolicyError, SettingsError, RuntimeError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except (OSError, SQLAlchemyError) as error:
        # Only the type: driver messages can include connection details.
        print(f"error: database unavailable ({type(error).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
