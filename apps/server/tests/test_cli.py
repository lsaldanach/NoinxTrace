"""Operator CLI output checks with synthetic passwords and no database."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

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
