"""Operator CLI output checks with synthetic passwords and no database."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.exc import SQLAlchemyError

from app import cli
from app.core.settings import PasswordSettings

GENERATED_PASSWORD = "synthetic-generated-passphrase-7"


@pytest.fixture(params=["bootstrap", "set-password"])
def command(request):
    args = [request.param, "--username", "first-admin", "--generate-password"]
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
