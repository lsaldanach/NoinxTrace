"""Host-side commands, including ``bootstrap``, ``set-password`` and ``regress``.

Run them on the host as ``python -m app.cli <command>``, with
``NOINXTRACE_DATABASE_URL`` set to the schema owner.
The password is typed at a hidden prompt or generated and printed once to the
terminal. It never appears in arguments, the environment, files or logs.
``create-project``, ``add-user``, ``set-role``, ``remove-member``,
``disable-user``, ``enable-user`` and ``users`` administer accounts.
``set-search`` switches the opt-in text projection of one project.
``projects`` lists project metadata; ``set-budget``, ``set-replay`` and
``set-judge`` manage provider policy.
``prices`` lists token prices and ``set-price`` registers a new USD version.
``uncertain-jobs`` lists held provider jobs and ``settle-job`` records a verified
charge for one of them. Both require the schema owner's connection.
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
import re
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

from app import encryption, pricing, project_policy
from app.core import ingest_keys
from app.core.authorization import Role
from app.core.bootstrap import (
    BootstrapError,
    add_user,
    create_first_administrator,
    create_project,
    disable_user,
    enable_user,
    generate_password,
    list_users,
    remove_member,
    set_password,
    set_role,
)
from app.core.crypto import load_keyring
from app.core.passwords import PasswordPolicyError, PasswordService
from app.core.settings import SettingsError, load_password_settings
from app.db.models import Job
from app.db.session import create_database_engine, create_session_factory
from app.evaluation.cli import add_regress_command, run_regress
from app.ingest.search_text import SearchEncrypted, set_search_enabled
from app.jobs.service import (
    SETTLEMENT_LEASE_GRACE,
    BudgetExceeded,
    JobService,
    JobSettlementError,
)
from app.provider_gateway import MODEL_ID, OPENAI_PROVIDER
from app.read.cursors import utc_text
from app.recovery import quarantine_outbound, revoke_restored_key
from app.retention import DATA_CLASSES, MAX_BATCH_SIZE, reconcile_trace, sweep

ACTIVATION_WARNING = (
    "Encryption permanently deletes the project's search text, replay results, "
    "captured dataset cases and the evaluation outputs derived from them. It "
    "cannot be turned off, and from then on captured input and output are "
    "retained, encrypted."
)
PROVIDER_WARNING = "Approved requests will send project content to the provider."
PROJECT_COMMANDS = ("projects", "set-budget", "set-replay", "set-judge")
PRICE_COMMANDS = ("prices", "set-price")
# add-user is not listed: it reads a password, like bootstrap and set-password.
ACCOUNT_COMMANDS = (
    "create-project",
    "set-role",
    "remove-member",
    "disable-user",
    "enable-user",
    "users",
)
SETTLEMENT_COMMANDS = ("uncertain-jobs", "settle-job")
UNCERTAIN_JOB_LIMIT = 100


def _public_id(value: str) -> str:
    # A damaged record line must stop the restore, not pass as an unknown key.
    # The message never repeats the value: it could be a whole key.
    if not ingest_keys.is_public_id(value):
        raise argparse.ArgumentTypeError("expected 32 lowercase hexadecimal digits")
    return value


def _parse_uuid(value: str, *, kind: str) -> UUID:
    try:
        return UUID(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a {kind} UUID") from None


_project_id = partial(_parse_uuid, kind="project")


def _limit_cents(value: str) -> int:
    if re.fullmatch(r"[0-9]{1,19}", value):
        limit = int(value)
        if limit <= project_policy.MAX_LIMIT_CENTS:
            return limit
    raise argparse.ArgumentTypeError(
        f"expected whole cents from 0 to {project_policy.MAX_LIMIT_CENTS}"
    )


def _model_id(value: str) -> str:
    if not re.fullmatch(MODEL_ID, value):
        raise argparse.ArgumentTypeError("expected a valid provider model ID")
    return value


def _price_label(value: str, *, limit: int) -> str:
    if not value.strip() or len(value) > limit or not value.isprintable():
        raise argparse.ArgumentTypeError(
            f"expected a printable label up to {limit} characters"
        )
    return value


def _price_rate(value: str) -> Decimal:
    if not re.fullmatch(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)", value):
        raise argparse.ArgumentTypeError(
            "expected a nonnegative decimal without an exponent"
        )
    whole, _, fraction = value.partition(".")
    whole = whole.lstrip("0") or "0"
    if len(fraction) > 12:
        raise argparse.ArgumentTypeError("at most 12 fractional digits are allowed")
    if len(whole) > 8:
        raise argparse.ArgumentTypeError("rate must be less than 100000000")
    return Decimal(f"{whole}.{fraction}")


def _price_time(value: str) -> datetime:
    if re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}"
        r"(?::[0-9]{2}(?:\.[0-9]{1,6})?)?(?:Z|[+-](?:[01][0-9]|2[0-3]):?[0-5][0-9])",
        value,
    ):
        try:
            return datetime.fromisoformat(value).astimezone(UTC)
        except (ValueError, OverflowError):
            pass
    raise argparse.ArgumentTypeError(
        "expected a valid ISO date-time with Z or a UTC offset"
    )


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
    project = commands.add_parser(
        "create-project", help="create a project for an existing account"
    )
    project.add_argument("--name", required=True)
    project.add_argument("--admin", required=True, metavar="USERNAME")
    member = commands.add_parser("add-user", help="create an account in a project")
    member.add_argument("--username", required=True)
    member.add_argument("--project-id", required=True, type=_project_id)
    member.add_argument("--role", required=True, choices=[r.value for r in Role])
    member.add_argument("--generate-password", action="store_true")
    role = commands.add_parser(
        "set-role", help="add an existing account to a project or change its role"
    )
    role.add_argument("--username", required=True)
    role.add_argument("--project-id", required=True, type=_project_id)
    role.add_argument("--role", required=True, choices=[r.value for r in Role])
    removal = commands.add_parser(
        "remove-member", help="remove an account from a project"
    )
    removal.add_argument("--username", required=True)
    removal.add_argument("--project-id", required=True, type=_project_id)
    disable = commands.add_parser(
        "disable-user", help="disable an account and end its sessions"
    )
    disable.add_argument("--username", required=True)
    enable = commands.add_parser("enable-user", help="enable a disabled account")
    enable.add_argument("--username", required=True)
    commands.add_parser("users", help="list accounts, their state and project roles")
    search = commands.add_parser(
        "set-search",
        help="enable or disable the prompt and response text search of a project",
    )
    search.add_argument("--project-id", required=True)
    switch = search.add_mutually_exclusive_group(required=True)
    switch.add_argument("--enable", dest="enabled", action="store_const", const=True)
    switch.add_argument("--disable", dest="enabled", action="store_const", const=False)
    commands.add_parser("projects", help="list project IDs, policies and budgets")
    budget = commands.add_parser("set-budget", help="set a cumulative USD budget")
    budget.add_argument("--project-id", required=True, type=_project_id)
    budget.add_argument("--limit-cents", required=True, type=_limit_cents)
    budget.add_argument(
        "--apply",
        action="store_true",
        help="confirm a higher limit while replay or judging is on",
    )
    replay = commands.add_parser(
        "set-replay", help="switch replay on or off", description=PROVIDER_WARNING
    )
    replay.add_argument("--project-id", required=True, type=_project_id)
    replay_switch = replay.add_mutually_exclusive_group(required=True)
    replay_switch.add_argument("--on", dest="enabled", action="store_const", const=True)
    replay_switch.add_argument(
        "--off", dest="enabled", action="store_const", const=False
    )
    replay.add_argument("--apply", action="store_true", help="confirm enabling replay")
    judge = commands.add_parser(
        "set-judge",
        help="approve a judge model or turn it off",
        description=PROVIDER_WARNING,
    )
    judge.add_argument("--project-id", required=True, type=_project_id)
    judge_switch = judge.add_mutually_exclusive_group(required=True)
    judge_switch.add_argument("--model", type=_model_id)
    judge_switch.add_argument("--off", dest="model", action="store_const", const=None)
    judge.add_argument("--apply", action="store_true", help="confirm approving a model")
    uncertain = commands.add_parser(
        "uncertain-jobs",
        help="list held replay and judge jobs for one project",
        allow_abbrev=False,
    )
    uncertain.add_argument("--project-id", required=True, type=_project_id)
    settle = commands.add_parser(
        "settle-job",
        help="preview or record a verified charge on a held job",
        allow_abbrev=False,
    )
    settle.add_argument("--project-id", required=True, type=_project_id)
    settle.add_argument(
        "--job-id", required=True, type=partial(_parse_uuid, kind="job")
    )
    settle.add_argument("--spent-cents", required=True, type=_limit_cents)
    settle.add_argument("--apply", action="store_true", help="record the settlement")
    commands.add_parser(
        "prices", help="list token price versions and validity intervals"
    )
    price = commands.add_parser(
        "set-price",
        help="register a new USD token price version",
        description="Copy both USD rates per million tokens from your provider's pricing page.",
    )
    price.add_argument(
        "--provider",
        default=OPENAI_PROVIDER,
        type=partial(_price_label, limit=64),
        help=f"exact provider label (default: {OPENAI_PROVIDER})",
    )
    price.add_argument("--model", required=True, type=partial(_price_label, limit=128))
    price.add_argument("--input-per-million", required=True, type=_price_rate)
    price.add_argument("--output-per-million", required=True, type=_price_rate)
    price.add_argument(
        "--effective-from",
        type=_price_time,
        help="ISO date-time with zone (default: now)",
    )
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
        elif args.command == "add-user":
            await add_user(
                factory,
                passwords,
                username=args.username,
                password=password,
                project_id=args.project_id,
                role=Role(args.role),
            )
            print(f"Created {args.role} {args.username.strip().lower()}.")
        else:
            await set_password(
                factory, passwords, username=args.username, password=password
            )
            print("Password replaced and every session of that account ended.")
        if generated:
            print(f"Password (shown once, store it now): {password}")
    finally:
        await engine.dispose()


def _printable(value: object) -> str:
    return "".join(c if c.isprintable() else " " for c in str(value))


async def _run_accounts(args: argparse.Namespace) -> None:
    engine = create_database_engine()
    factory = create_session_factory(engine)
    try:
        if args.command == "users":
            rows = await list_users(factory)
            lines = ["Username\tState\tProject ID\tProject\tRole"]
            lines += [
                "\t".join(
                    _printable(field)
                    for field in (
                        row.username,
                        "disabled" if row.disabled else "enabled",
                        row.project_id or "-",
                        row.project_name or "-",
                        row.role or "-",
                    )
                )
                for row in rows
            ]
        elif args.command == "create-project":
            project_id = await create_project(factory, name=args.name, admin=args.admin)
            lines = [f"Created project {project_id}."]
        elif args.command == "set-role":
            await set_role(
                factory,
                username=args.username,
                project_id=args.project_id,
                role=Role(args.role),
            )
            lines = [f"Role set to {args.role}."]
        elif args.command == "remove-member":
            await remove_member(
                factory, username=args.username, project_id=args.project_id
            )
            lines = ["Membership removed."]
        elif args.command == "disable-user":
            await disable_user(factory, username=args.username)
            lines = ["Account disabled and every session of that account ended."]
        else:
            await enable_user(factory, username=args.username)
            lines = ["Account enabled."]
    finally:
        await engine.dispose()
    for line in lines:
        print(line)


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


async def _run_projects(args: argparse.Namespace) -> None:
    engine = create_database_engine()
    try:
        async with create_session_factory(engine).begin() as db:
            if args.command == "projects":
                lines = await project_policy.list_projects(db)
            elif args.command == "set-budget":
                await project_policy.set_budget(
                    db, args.project_id, args.limit_cents, confirmed=args.apply
                )
                lines = [f"Budget limit set to {args.limit_cents} USD cents."]
            elif args.command == "set-replay":
                await project_policy.set_replay(db, args.project_id, args.enabled)
                lines = ["Replay enabled." if args.enabled else "Replay disabled."]
            else:
                await project_policy.set_judge(db, args.project_id, args.model)
                lines = ["Judge model approved." if args.model else "Judge disabled."]
    finally:
        await engine.dispose()
    for line in lines:
        print(line)


async def _run_uncertain_jobs(args: argparse.Namespace) -> None:
    engine = create_database_engine()
    try:
        sessions = create_session_factory(engine)
        listing = args.command == "uncertain-jobs"
        async with sessions() as db:
            if not await db.scalar(
                sa.text("""
                SELECT count(*) = 2 FROM pg_catalog.pg_class AS relation
                JOIN pg_catalog.pg_roles AS owner ON owner.oid = relation.relowner
                WHERE owner.rolname = current_user
                  AND relation.oid IN (pg_catalog.to_regclass('jobs'),
                                       pg_catalog.to_regclass('project_job_budgets'))
            """)
            ):
                raise JobSettlementError(
                    "Run this command with the schema owner database role"
                )
            if listing:
                rows = (
                    await db.execute(
                        sa.select(
                            Job.id,
                            Job.operation,
                            Job.state,
                            Job.dispatched_at,
                            Job.ceiling_units,
                            Job.lease_version,
                        )
                        .where(
                            Job.project_id == args.project_id,
                            Job.operation.in_(("replay", "judge")),
                            Job.currency == "USD",
                            sa.or_(
                                Job.state == "uncertain",
                                sa.and_(
                                    Job.state == "dispatching",
                                    Job.lease_until
                                    <= sa.func.statement_timestamp()
                                    - SETTLEMENT_LEASE_GRACE,
                                ),
                            ),
                        )
                        .order_by(Job.dispatched_at, Job.id)
                        .limit(UNCERTAIN_JOB_LIMIT + 1)
                    )
                ).all()
        if listing:
            print("job_id\toperation\tstate\tdispatched_at\treserved_cents\tversion")
            for job_id, operation, state, dispatched_at, reserved, version in rows[
                :UNCERTAIN_JOB_LIMIT
            ]:
                print(
                    f"{job_id}\t{operation}\t{state}\t{utc_text(dispatched_at)}\t{reserved}\t{version}"
                )
            if len(rows) > UNCERTAIN_JOB_LIMIT:
                print("List limit reached. Settle reviewed jobs to see more.")
            return

        async def deny_dispatch(*_):
            return False

        try:
            state, reserved, version = await JobService(
                sessions, authorize=deny_dispatch
            ).settle_provider_job(
                args.project_id,
                args.job_id,
                actual_units=args.spent_cents,
                apply=args.apply,
            )
        except BudgetExceeded:
            raise JobSettlementError("Unable to settle the reservation") from None
        if args.apply:
            print(
                f"Settled {args.job_id} as failed with {args.spent_cents} USD cents spent."
            )
        else:
            print(
                f"Would mark {args.job_id} version {version} ({state}) as failed, "
                f"record {args.spent_cents} USD cents spent and release "
                f"{reserved - args.spent_cents} unused cents. Use --apply to settle."
            )
    finally:
        await engine.dispose()


async def _run_prices(args: argparse.Namespace) -> None:
    engine = create_database_engine()
    try:
        async with create_session_factory(engine).begin() as db:
            if args.command == "prices":
                rows = await pricing.list_prices(db)
            else:
                price = await pricing.set_price(
                    db,
                    args.provider,
                    args.model,
                    args.input_per_million,
                    args.output_per_million,
                    args.effective_from,
                )
    finally:
        await engine.dispose()
    if args.command == "set-price":
        print(
            f"Registered USD price version {price.version} from {price.effective_from.isoformat()}."
        )
        return
    print(
        "Provider\tModel\tVersion\tCurrency\tInput per million\tOutput per million\tFrom\tUntil"
    )
    for row in rows:
        fields = (
            row.provider,
            row.model,
            row.version,
            row.currency,
            format(row.input_per_million, "f"),
            format(row.output_per_million, "f"),
            row.effective_from.isoformat(),
            row.effective_until.isoformat() if row.effective_until else "open",
        )
        print(
            "\t".join(
                "".join(c if c.isprintable() else " " for c in field)
                for field in fields
            )
        )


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
    enables_provider = (args.command == "set-replay" and args.enabled) or (
        args.command == "set-judge" and args.model is not None
    )
    if enables_provider:
        if not args.apply:
            parser.error(f"{PROVIDER_WARNING} Use --apply to confirm.")
        print(PROVIDER_WARNING, file=sys.stderr)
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
        elif args.command in PROJECT_COMMANDS:
            asyncio.run(_run_projects(args))
        elif args.command in ACCOUNT_COMMANDS:
            asyncio.run(_run_accounts(args))
        elif args.command in PRICE_COMMANDS:
            asyncio.run(_run_prices(args))
        elif args.command in SETTLEMENT_COMMANDS:
            asyncio.run(_run_uncertain_jobs(args))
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
    except (
        BootstrapError,
        PasswordPolicyError,
        SettingsError,
        project_policy.ProjectPolicyError,
        pricing.PriceScheduleError,
        JobSettlementError,
        RuntimeError,
    ) as error:
        message = str(error)
        if args.command in SETTLEMENT_COMMANDS and isinstance(error, RuntimeError):
            message = "Unable to configure or use the owner database connection"
        elif password and password in message:
            message = "password operation failed"
    except (OSError, SQLAlchemyError) as error:
        # Only the type: driver messages can include connection details.
        if args.command in ("retention", "reconcile-deletion") and _timed_out(error):
            message = (
                "a time limit cancelled this batch and nothing in it was applied; "
                "earlier batches stay. It is safe to run the command again, with a "
                "smaller --batch-size if it repeats"
            )
        elif (
            args.command
            in (*PROJECT_COMMANDS, *PRICE_COMMANDS, *ACCOUNT_COMMANDS, "add-user")
            and getattr(getattr(error, "orig", None), "sqlstate", None) == "42501"
        ):
            message = "Run this command with the schema owner database role"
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
