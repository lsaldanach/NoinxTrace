"""Host-side commands, including ``bootstrap``, ``set-password`` and ``regress``.

Run them as ``py -m app.cli <command>``.

Run them with ``NOINXTRACE_DATABASE_URL`` set to the schema owner, on the host.
The password is typed at a hidden prompt or generated and printed once to the
terminal. It never appears in arguments, the environment, files or logs.
``set-search`` switches the opt-in text projection of one project.
``encrypt-project``, ``rotate-data-key``, ``rewrap-keys`` and
``encryption-status`` manage capture encryption; see docs/ENCRYPTION.md.
``regress`` runs one queued regression run offline and reports it by exit status:
0 passed, 10 regressed, 20 infrastructure error, 30 cancelled, 40 still pending.
Usage errors exit 2 and any other failure exits 1. It never calls a provider.
``quarantine-outbound``, ``revoke-key`` and ``reconcile-deletion`` are for a
restored copy, before the runtime role may connect to it.
"""

import argparse
import asyncio
import getpass
import logging
import sys
from collections.abc import Sequence
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from app import encryption
from app.core import ingest_keys
from app.core.bootstrap import (
    BootstrapError,
    create_first_administrator,
    generate_password,
    set_password,
)
from app.core.crypto import load_keyring
from app.core.passwords import PasswordPolicyError, PasswordService
from app.core.settings import SettingsError, load_password_settings
from app.db.session import create_database_engine, create_session_factory
from app.evaluation.cli import add_regress_command, run_regress
from app.ingest.search_text import SearchEncrypted, set_search_enabled
from app.recovery import quarantine_outbound, revoke_restored_key
from app.retention import DATA_CLASSES, MAX_BATCH_SIZE, reconcile_trace, sweep

ACTIVATION_WARNING = (
    "Encryption permanently deletes the project's search text, replay results, "
    "captured dataset cases and the evaluation outputs derived from them. It "
    "cannot be turned off, and from then on captured input and output are "
    "retained, encrypted."
)


def _public_id(value: str) -> str:
    # A damaged record line must stop the restore, not pass as an unknown key.
    # The message never repeats the value: it could be a whole key.
    if not ingest_keys.is_public_id(value):
        raise argparse.ArgumentTypeError("expected 32 lowercase hexadecimal digits")
    return value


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
    retention = commands.add_parser("retention", help="run bounded lifecycle batches")
    retention.add_argument("--project-id", required=True, type=UUID)
    retention.add_argument(
        "--class",
        dest="data_class",
        choices=DATA_CLASSES,
        required=True,
    )
    retention.add_argument(
        "--days",
        type=int,
        help="the project's own age limit; required for every class but deletions",
    )
    retention.add_argument(
        "--batch-size",
        type=int,
        choices=range(1, MAX_BATCH_SIZE + 1),
        default=50,
        metavar="1..100",
    )
    retention.add_argument(
        "--batches", type=int, choices=range(1, 10_001), default=1, metavar="1..10000"
    )
    retention.add_argument("--apply", action="store_true", required=True)
    restore = commands.add_parser(
        "reconcile-deletion", help="restore one trace deletion marker"
    )
    restore.add_argument("--project-id", required=True, type=UUID)
    restore.add_argument("--trace-id", required=True, type=UUID)
    restore.add_argument("--apply", action="store_true", required=True)
    quarantine = commands.add_parser(
        "quarantine-outbound",
        help="on a restored copy, hold provider work and turn replay and judge off",
    )
    quarantine.add_argument("--apply", action="store_true", required=True)
    revoke = commands.add_parser("revoke-key", help="reapply one key revocation")
    revoke.add_argument("--project-id", required=True, type=UUID)
    revoke.add_argument("--public-id", required=True, type=_public_id)
    revoke.add_argument("--apply", action="store_true", required=True)
    for name, description, details in (
        (
            "encrypt-project",
            "start or resume capture encryption of a project (deletes data)",
            "Start or resume capture encryption of a project. " + ACTIVATION_WARNING,
        ),
        (
            "rotate-data-key",
            "start or resume a data key rotation of a project",
            None,
        ),
    ):
        command = commands.add_parser(name, help=description, description=details)
        if name == "encrypt-project":
            command.add_argument(
                "--delete-derived-copies",
                action="store_true",
                help="confirm the permanent deletion; needed to start, not to resume",
            )
        command.add_argument("--project-id", required=True, type=UUID)
        command.add_argument(
            "--batch-size",
            type=int,
            choices=range(1, encryption.MAX_BATCH_SIZE + 1),
            default=50,
            metavar="1..100",
        )
        command.add_argument(
            "--batches",
            type=int,
            choices=range(1, 10_001),
            default=10_000,
            metavar="1..10000",
        )
        command.add_argument("--apply", action="store_true", required=True)
    rewrap = commands.add_parser(
        "rewrap-keys", help="rewrap project keys under the current operator key"
    )
    rewrap.add_argument("--apply", action="store_true", required=True)
    commands.add_parser("encryption-status", help="list keys in use, no key material")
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
    except SearchEncrypted:
        raise BootstrapError(
            "This project is encrypted; text search is not available for it"
        ) from None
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


async def _run_retention(args: argparse.Namespace) -> None:
    engine = create_database_engine()
    factory = create_session_factory(engine)
    try:
        if args.command == "reconcile-deletion":
            async with factory.begin() as db:
                await reconcile_trace(db, args.project_id, args.trace_id)
            print("Deletion marker reconciled.")
            return
        total = 0
        idle = False
        for _ in range(args.batches):
            async with factory.begin() as db:
                processed = await sweep(
                    db,
                    args.project_id,
                    args.data_class,
                    days=args.days,
                    limit=args.batch_size,
                )
            total += processed
            if not processed:
                idle = True
                break
        print(
            f"Processed {total} work items. "
            + ("Idle." if idle else "Batch limit reached.")
        )
    except ValueError as error:
        raise BootstrapError(str(error)) from None
    finally:
        await engine.dispose()


async def _run_recovery(args: argparse.Namespace) -> None:
    engine = create_database_engine()
    # Show the key lifecycle event, which no handler would print otherwise.
    handler = logging.StreamHandler(sys.stderr)
    level = ingest_keys.logger.level
    ingest_keys.logger.addHandler(handler)
    ingest_keys.logger.setLevel(logging.INFO)
    try:
        async with create_session_factory(engine).begin() as db:
            if args.command == "revoke-key":
                found = await revoke_restored_key(db, args.project_id, args.public_id)
            else:
                held, replay_off, judge_off = await quarantine_outbound(db)
    finally:
        ingest_keys.logger.removeHandler(handler)
        ingest_keys.logger.setLevel(level)
        await engine.dispose()
    # Printed after the commit.
    if args.command == "quarantine-outbound":
        print(
            f"Held {held} unfinished jobs as uncertain. "
            f"Turned replay off for {replay_off} projects "
            f"and judging off for {judge_off} projects."
        )
    elif found:
        print("Key revoked.")
    else:
        print("This copy has no such key in that project. Nothing changed.")


async def _confirm_activation(factory, args: argparse.Namespace) -> None:
    """Before the first start, say what is lost and require the confirmation."""
    state, counts = await encryption.derived_copies(factory, args.project_id)
    if state is not None:
        return
    found = ", ".join(f"{count} {label}" for label, count in counts.items())
    message = f"{ACTIVATION_WARNING} This project has {found}."
    if not args.delete_derived_copies:
        raise BootstrapError(
            f"Nothing changed. {message} To proceed, add --delete-derived-copies"
        )
    print(message, flush=True)


async def _run_encryption(args: argparse.Namespace) -> None:
    ring = load_keyring()
    if ring is None and args.command != "encryption-status":
        raise BootstrapError("Configure NOINXTRACE_KEKS_FILE or NOINXTRACE_KEKS")
    engine = create_database_engine()
    factory = create_session_factory(engine)
    try:
        if args.command == "encryption-status":
            for row in await encryption.encryption_status(factory):
                project, state, kek_id, data, fingerprint, unprotected = row
                print(
                    f"project={project} state={state} operator_key={kek_id} "
                    f"data_keys={data} fingerprint_keys={fingerprint} "
                    f"unprotected_spans={unprotected}"
                )
                if state == "active" and unprotected:
                    print("Unprotected spans found: run encrypt-project again.")
        elif args.command == "rewrap-keys":
            total = await encryption.rewrap_keys(factory, ring)
            print(f"Rewrapped {total} keys under operator key {ring.current}.")
        else:
            if args.command == "encrypt-project":
                await _confirm_activation(factory, args)
            run = (
                encryption.encrypt_project
                if args.command == "encrypt-project"
                else encryption.rotate_data_key
            )
            total, done = await run(
                factory,
                ring,
                args.project_id,
                batch_size=args.batch_size,
                batches=args.batches,
            )
            print(f"Rewrote {total} spans.")
            if not done:
                print("Not finished: batch limit reached. Run the command again.")
            elif args.command == "rotate-data-key":
                print("Data key rotation complete; unused data keys deleted.")
            else:
                print(
                    "Encryption active. Search, replay and captured dataset cases "
                    "are unavailable for this project. Earlier plaintext can remain "
                    "in WAL, dead rows and older backups; see docs/ENCRYPTION.md."
                )
    except ValueError as error:
        raise BootstrapError(str(error)) from None
    finally:
        await engine.dispose()


def _timed_out(error: Exception) -> bool:
    # PostgreSQL query_canceled (statement_timeout) and lock_not_available.
    state = getattr(getattr(error, "orig", None), "sqlstate", None)
    return state in ("57014", "55P03")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    # There is no implicit age: a default could remove data a longer policy keeps.
    needs_age = args.command == "retention" and args.data_class != "deletions"
    if needs_age and args.days is None:
        parser.error(f"--days is required for --class {args.data_class}")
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
        elif args.command in ("retention", "reconcile-deletion"):
            asyncio.run(_run_retention(args))
        elif args.command in (
            "encrypt-project",
            "rotate-data-key",
            "rewrap-keys",
            "encryption-status",
        ):
            asyncio.run(_run_encryption(args))
        elif args.command in ("quarantine-outbound", "revoke-key"):
            asyncio.run(_run_recovery(args))
        else:
            password, generated = _read_password(args.generate_password)
            asyncio.run(_run(args, password, generated))
    except (BootstrapError, PasswordPolicyError, SettingsError, RuntimeError) as error:
        message = str(error)
        if password and password in message:
            message = "password operation failed"
    except (OSError, SQLAlchemyError) as error:
        # Only the type: driver messages can include connection details.
        if args.command in ("retention", "reconcile-deletion") and _timed_out(error):
            message = (
                "a time limit cancelled this batch and nothing in it was applied; "
                "earlier batches stay. It is safe to run the command again, with a "
                "smaller --batch-size if it repeats"
            )
        else:
            message = f"database unavailable ({type(error).__name__})"
    except Exception:  # noqa: BLE001
        # Unexpected errors may contain credentials in their messages.
        message = "operation failed"
    else:
        return 0

    print(f"error: {message}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
