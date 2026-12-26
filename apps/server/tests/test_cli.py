"""Operator CLI output checks with synthetic passwords and no database."""

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from app import cli
from app.core.settings import PasswordSettings
from app.db import session

GENERATED_PASSWORD = "synthetic-generated-passphrase-7"
PROJECT_ID = "00000000-0000-4000-8000-000000000001"
JOB_ID = "00000000-0000-4000-8000-000000000002"
SETTLE_ARGS = ["settle-job", "--project-id", PROJECT_ID, "--job-id", JOB_ID]
PRICE_ARGS = [
    "set-price",
    "--model",
    "fixture-model",
    "--input-per-million",
    "0.012",
    "--output-per-million",
    "0.034",
]


@pytest.mark.parametrize(
    "value, message",
    [
        ("garbage", "nonnegative decimal"),
        ("NaN", "nonnegative decimal"),
        ("Infinity", "nonnegative decimal"),
        ("1e2", "without an exponent"),
        ("-0.01", "nonnegative decimal"),
        ("0.1234567890120", "at most 12 fractional digits"),
        ("100000000", "less than 100000000"),
    ],
)
@pytest.mark.parametrize("flag", ["--input-per-million", "--output-per-million"])
def test_set_price_rejects_invalid_rates_before_connecting(
    value, message, flag, monkeypatch, capsys
):
    engine = Mock()
    monkeypatch.setattr(cli, "create_database_engine", engine)
    argv = PRICE_ARGS.copy()
    argv[argv.index(flag) + 1] = value
    with pytest.raises(SystemExit) as stopped:
        cli.main(argv)
    assert stopped.value.code == 2
    assert message in capsys.readouterr().err
    engine.assert_not_called()


@pytest.mark.parametrize(
    "value",
    [
        "2030-01-02",
        "2030-01-02T12:30:00",
        "2030-02-30T12:30:00Z",
        "2030-01-02T12:30:00+00:60",
        "2030-01-02T12:30:00.1234567Z",
        "0001-01-01T00:00:00+01:00",
    ],
)
def test_set_price_refuses_invalid_or_unzoned_dates(value, capsys):
    with pytest.raises(SystemExit) as stopped:
        cli.main([*PRICE_ARGS, "--effective-from", value])
    assert stopped.value.code == 2
    assert "ISO date-time with Z or a UTC offset" in capsys.readouterr().err


def test_set_price_defaults_and_accepts_exact_trace_labels(monkeypatch):
    operation = AsyncMock()
    monkeypatch.setattr(cli, "_run_prices", operation)
    assert cli.main(PRICE_ARGS) == 0
    args = operation.await_args.args[0]
    assert args.provider == cli.OPENAI_PROVIDER
    assert args.effective_from is None
    assert args.input_per_million == Decimal("0.012")

    assert (
        cli.main(
            [
                "set-price",
                "--provider",
                "FixtureProvider",
                "--model",
                "fixture/model:tag",
                "--input-per-million",
                "0",
                "--output-per-million",
                "99999999.999999999999",
                "--effective-from",
                "2030-01-02T12:30:00+04:00",
            ]
        )
        == 0
    )
    args = operation.await_args.args[0]
    assert args.provider == "FixtureProvider"
    assert args.model == "fixture/model:tag"
    assert args.input_per_million == Decimal(0)
    assert args.output_per_million == Decimal("99999999.999999999999")
    assert args.effective_from == datetime(2030, 1, 2, 8, 30, tzinfo=UTC)
    assert cli.main(["prices"]) == 0
    assert operation.await_args.args[0].command == "prices"


def test_set_price_help_names_rate_source(capsys):
    with pytest.raises(SystemExit) as stopped:
        cli.main(["set-price", "--help"])
    assert stopped.value.code == 0
    assert "your provider's pricing page" in capsys.readouterr().out


def test_set_price_reports_schedule_error(monkeypatch, capsys):
    message = "Effective time overlaps an existing price interval"
    monkeypatch.setattr(
        cli,
        "_run_prices",
        AsyncMock(side_effect=cli.pricing.PriceScheduleError(message)),
    )
    assert cli.main(PRICE_ARGS) == 1
    assert capsys.readouterr().err == f"error: {message}\n"


def test_projects_prints_one_metadata_line_per_project():
    db = SimpleNamespace(
        execute=AsyncMock(
            return_value=[
                (
                    PROJECT_ID,
                    "Fixture\x1b\n\t\u202ename",
                    True,
                    None,
                    False,
                    None,
                    "USD",
                    90,
                    30,
                    15,
                )
            ]
        )
    )
    lines = asyncio.run(cli.project_policy.list_projects(db))
    assert lines[1:] == [
        f"{PROJECT_ID}\tFixture    name\ton\toff\toff\toff\tUSD 90 / 30 / 15"
    ]


@pytest.mark.parametrize(
    "command, option",
    [("set-replay", ["--on"]), ("set-judge", ["--model", "fixture-v1"])],
)
def test_provider_enable_requires_apply(command, option, monkeypatch, capsys):
    engine = Mock()
    monkeypatch.setattr(cli, "create_database_engine", engine)
    with pytest.raises(SystemExit) as stopped:
        cli.main([command, "--project-id", PROJECT_ID, *option])
    assert stopped.value.code == 2
    error = capsys.readouterr().err
    assert "send project content to the provider" in error
    assert "--apply" in error
    engine.assert_not_called()


@pytest.mark.parametrize(
    "option",
    [
        ["set-replay"],
        ["set-replay", "--on", "--off"],
        ["set-judge"],
        ["set-judge", "--off", "--model", "fixture-v1"],
        ["set-judge", "--model", "fixture/private", "--apply"],
        ["set-judge", "--model", "x" * 129, "--apply"],
        ["set-budget", "--limit-cents", "-1"],
        ["set-budget", "--limit-cents", "0.01"],
        ["set-budget", "--limit-cents", str(1 << 63)],
    ],
)
def test_provider_parser_rejects_invalid_options(option):
    with pytest.raises(SystemExit) as stopped:
        cli.main([*option, "--project-id", PROJECT_ID])
    assert stopped.value.code == 2


@pytest.mark.parametrize(
    "argv, warns",
    [
        (["projects"], False),
        (["set-budget", "--limit-cents", "0"], False),
        (["set-budget", "--limit-cents", str((1 << 63) - 1)], False),
        (["set-replay", "--off"], False),
        (["set-judge", "--off"], False),
        (["set-replay", "--on", "--apply"], True),
        (["set-judge", "--model", "fixture.v1-a_b", "--apply"], True),
    ],
)
def test_project_commands_dispatch_without_password(argv, warns, monkeypatch, capsys):
    operation = AsyncMock()
    monkeypatch.setattr(cli, "_run_projects", operation)
    if argv != ["projects"]:
        argv = [*argv, "--project-id", PROJECT_ID]
    assert cli.main(argv) == 0
    operation.assert_awaited_once()
    assert ("send project content to the provider" in capsys.readouterr().err) == warns


def test_project_command_reports_safe_policy_error(monkeypatch, capsys):
    operation = AsyncMock(
        side_effect=cli.project_policy.ProjectPolicyError("No such project")
    )
    monkeypatch.setattr(cli, "_run_projects", operation)
    assert cli.main(["set-judge", "--project-id", PROJECT_ID, "--off"]) == 1
    assert capsys.readouterr().err == "error: No such project\n"


@pytest.mark.parametrize(
    "argv",
    [
        ["uncertain-jobs"],
        ["uncertain-jobs", "--project-id", "invalid"],
        ["settle-job", "--project-id", PROJECT_ID, "--spent-cents", "0"],
        [
            "settle-job",
            "--project-id",
            PROJECT_ID,
            "--job-id",
            "invalid",
            "--spent-cents",
            "0",
        ],
        SETTLE_ARGS,
        [*SETTLE_ARGS, "--spent-cents", "-1"],
        [*SETTLE_ARGS, "--spent-cents", "0.5"],
        [*SETTLE_ARGS, "--spent-cents", str(1 << 63)],
        [*SETTLE_ARGS, "--spent-cents", "0", "--app"],
    ],
)
def test_settlement_parser_refuses_before_connecting(argv, monkeypatch):
    engine = Mock()
    monkeypatch.setattr(cli, "create_database_engine", engine)
    with pytest.raises(SystemExit) as stopped:
        cli.main(argv)
    assert stopped.value.code == 2
    engine.assert_not_called()


@pytest.mark.parametrize("flags", [[], ["--apply"]])
def test_settlement_parser_requires_explicit_apply(flags, monkeypatch):
    operation = AsyncMock()
    monkeypatch.setattr(cli, "_run_uncertain_jobs", operation)
    assert cli.main([*SETTLE_ARGS, "--spent-cents", "0", *flags]) == 0
    args = operation.await_args.args[0]
    assert str(args.project_id) == PROJECT_ID
    assert str(args.job_id) == JOB_ID
    assert args.spent_cents == 0
    assert args.apply is bool(flags)
    assert cli.main(["uncertain-jobs", "--project-id", PROJECT_ID]) == 0
    assert operation.await_args.args[0].command == "uncertain-jobs"


@pytest.mark.parametrize(
    "argv",
    [
        ["uncertain-jobs", "--project-id", PROJECT_ID],
        [*SETTLE_ARGS, "--spent-cents", "0"],
    ],
)
def test_settlement_uses_owner_connection_and_hides_connection_errors(
    argv, monkeypatch, capsys
):
    url = make_url("postgresql+asyncpg://").set(password="synthetic-password")
    monkeypatch.setattr(session, "database_url", lambda: url)
    engine = Mock(side_effect=SQLAlchemyError("synthetic connection detail"))
    monkeypatch.setattr(session, "create_async_engine", engine)
    assert cli.main(argv) == 1
    assert engine.call_args.args == (url,)
    assert engine.call_args.kwargs["hide_parameters"] is True
    assert capsys.readouterr().err == "error: database unavailable (SQLAlchemyError)\n"


@pytest.fixture(params=["bootstrap", "set-password", "add-user"])
def command(request):
    args = [request.param, "--username", "first-admin", "--generate-password"]
    if request.param == "add-user":
        args += ["--project-id", PROJECT_ID, "--role", "viewer"]
        return args, "add_user"
    if request.param == "bootstrap":
        return [
            *args,
            "--project-name",
            "Synthetic project",
        ], "create_first_administrator"
    return args, "set_password"


@pytest.fixture
def password_operation(monkeypatch, command):
    monkeypatch.setattr(cli, "_stdout_is_interactive", lambda: True)
    monkeypatch.setattr(cli, "generate_password", lambda: GENERATED_PASSWORD)
    monkeypatch.setattr(cli, "load_password_settings", PasswordSettings)
    monkeypatch.setattr(cli, "PasswordService", Mock())
    monkeypatch.setattr(
        cli, "create_database_engine", lambda: SimpleNamespace(dispose=AsyncMock())
    )
    monkeypatch.setattr(cli, "create_session_factory", Mock())
    operation = AsyncMock()
    monkeypatch.setattr(cli, command[1], operation)
    return operation


def test_non_tty_refuses_before_creating_a_password_or_accessing_database(
    monkeypatch, capsys, command
):
    generate = Mock(return_value=GENERATED_PASSWORD)
    engine = Mock()
    factory = Mock()
    monkeypatch.setattr(cli, "_stdout_is_interactive", lambda: False)
    monkeypatch.setattr(cli, "generate_password", generate)
    monkeypatch.setattr(cli, "create_database_engine", engine)
    monkeypatch.setattr(cli, "create_session_factory", factory)

    assert cli.main(command[0]) == 1

    generate.assert_not_called()
    engine.assert_not_called()
    factory.assert_not_called()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "interactive terminal" in captured.err
    assert "type a password" in captured.err
    assert GENERATED_PASSWORD not in captured.err


def test_tty_shows_generated_password_once(capsys, command, password_operation):
    assert cli.main(command[0]) == 0

    password_operation.assert_awaited_once()
    assert password_operation.await_args.kwargs["password"] == GENERATED_PASSWORD
    captured = capsys.readouterr()
    assert captured.out.count(GENERATED_PASSWORD) == 1
    assert captured.err == ""


@pytest.mark.parametrize("error_type", [RuntimeError, SQLAlchemyError, ValueError])
def test_password_is_omitted_from_failure_output(
    capsys, command, password_operation, error_type
):
    password_operation.side_effect = error_type(f"Failure with {GENERATED_PASSWORD}")

    assert cli.main(command[0]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("error: ")
    assert GENERATED_PASSWORD not in captured.err


def test_regress_exit_statuses_are_distinct_and_leave_usage_errors_alone(monkeypatch):
    from app.evaluation import cli as regress

    codes = {
        regress.PASSED,
        regress.REGRESSED,
        regress.INFRASTRUCTURE_ERROR,
        regress.CANCELLED,
        regress.PENDING,
    }
    # argparse owns 2 and the shared failure path owns 1.
    assert len(codes) == 5 and not codes & {1, 2}
    run = Mock(return_value=regress.REGRESSED)
    monkeypatch.setattr(cli, "run_regress", run)
    argv = ["regress", "--project-id", "p", "--run-id", "r"]
    assert cli.main(argv) == regress.REGRESSED
    run.assert_called_once()
    with pytest.raises(SystemExit) as usage:
        cli.main(["regress", "--project-id", "p"])
    assert usage.value.code == 2


def test_set_search_does_not_need_password_options(monkeypatch):
    operation = AsyncMock()
    monkeypatch.setattr(cli, "_run_search", operation)
    monkeypatch.setattr(cli, "_stdout_is_interactive", lambda: False)
    project = "00000000-0000-4000-8000-000000000001"
    assert cli.main(["set-search", "--project-id", project, "--enable"]) == 0
    operation.assert_awaited_once()


@pytest.mark.parametrize(
    "public_id",
    [
        "0" * 32 + "\r",
        "0" * 32 + "\r\n",
        "0" * 31,
        "A" * 32,
        "0" * 32 + "|extra",
    ],
    ids=["cr", "crlf", "truncated", "uppercase", "extra column"],
)
def test_revoke_key_refuses_a_damaged_public_id(public_id, capsys):
    arguments = ["revoke-key", "--project-id", str(uuid4()), "--apply"]
    with pytest.raises(SystemExit) as stopped:
        cli.main([*arguments, "--public-id", public_id])
    assert stopped.value.code == 2
    error = capsys.readouterr().err
    assert "32 lowercase hexadecimal digits" in error
    assert public_id.strip() not in error


@pytest.mark.parametrize(
    "argv",
    [
        ["add-user", "--username", "a", "--project-id", PROJECT_ID, "--role", "owner"],
        ["add-user", "--username", "a", "--project-id", "x", "--role", "viewer"],
        ["set-role", "--username", "a", "--project-id", PROJECT_ID],
        ["remove-member", "--username", "a"],
        ["create-project", "--name", "p"],
        ["set-password", "--username", "a", "--password", "x"],
        [
            "add-user",
            "--username",
            "a",
            "--project-id",
            PROJECT_ID,
            "--role",
            "viewer",
            "--password",
            "x",
        ],
    ],
)
def test_account_commands_reject_bad_arguments_before_connecting(argv, monkeypatch):
    engine = Mock()
    monkeypatch.setattr(cli, "create_database_engine", engine)
    with pytest.raises(SystemExit) as stopped:
        cli.main(argv)
    assert stopped.value.code == 2
    engine.assert_not_called()


def test_add_user_reads_the_password_twice_at_a_hidden_prompt(monkeypatch, capsys):
    operation = AsyncMock()
    monkeypatch.setattr(cli, "add_user", operation)
    monkeypatch.setattr(cli, "load_password_settings", PasswordSettings)
    monkeypatch.setattr(
        cli, "create_database_engine", lambda: SimpleNamespace(dispose=AsyncMock())
    )
    monkeypatch.setattr(cli, "create_session_factory", lambda engine: None)
    prompts = []

    def answer(prompt=""):
        prompts.append(prompt)
        return GENERATED_PASSWORD

    monkeypatch.setattr(cli.getpass, "getpass", answer)
    argv = ["add-user", "--username", "New-User", "--project-id", PROJECT_ID]
    assert cli.main([*argv, "--role", "operator"]) == 0
    assert prompts == ["Password: ", "Repeat password: "]
    assert operation.await_args.kwargs["password"] == GENERATED_PASSWORD
    output = capsys.readouterr()
    assert output.out == "Created operator new-user.\n"
    assert GENERATED_PASSWORD not in output.out + output.err
