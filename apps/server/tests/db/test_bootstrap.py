"""Operator bootstrap and password recovery from the host, on an empty database."""

import asyncio
import logging
import re

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import create_async_engine

from app import cli
from app.core.bootstrap import BootstrapError, create_first_administrator
from app.core.passwords import PasswordService
from app.core.settings import PasswordSettings
from app.db.session import create_database_engine, create_session_factory

# Synthetic values for tests only.
ORIGIN = "https://dashboard.test"
CHOSEN = "synthetic-chosen-passphrase-7"
COOKIE = "__Host-noinxtrace_session"
SHOWN = re.compile(r"Password \(shown once, store it now\): (\S+)")


def query(url, statement, **params):
    async def read():
        engine = create_async_engine(url, poolclass=pool.NullPool)
        try:
            async with engine.begin() as connection:
                result = await connection.execute(sa.text(statement), params)
                return [tuple(row) for row in result]
        finally:
            await engine.dispose()

    return asyncio.run(read())


def client_for(migrated_database, probe_app):
    app = probe_app(engine=create_database_engine())
    return TestClient(
        app,
        base_url="https://dashboard.test",
        raise_server_exceptions=False,
        client=("203.0.113.9", 50000),
    )


def login(client, username, password):
    return client.post(
        "/v1/session",
        json={"username": username, "password": password},
        headers={"Origin": ORIGIN},
    )


def test_bootstrap_generates_a_password_once_and_stores_only_a_hash(
    migrated_database, probe_app, capsys, caplog, monkeypatch
):
    monkeypatch.setattr(cli, "_stdout_is_interactive", lambda: True)
    caplog.set_level(logging.DEBUG)
    code = cli.main(
        [
            "bootstrap",
            "--username",
            "First.Admin",
            "--project-name",
            "Synthetic project",
            "--generate-password",
        ]
    )
    captured = capsys.readouterr()
    assert code == 0
    shown = SHOWN.findall(captured.out)
    assert len(shown) == 1
    password = shown[0]
    assert len(password) >= 24
    assert captured.err == ""
    assert password not in caplog.text

    principals = query(
        migrated_database, "SELECT username, password_hash FROM principals"
    )
    assert [row[0] for row in principals] == ["first.admin"]
    assert principals[0][1].startswith("$argon2id$")
    assert password not in principals[0][1]
    assert query(migrated_database, "SELECT count(*) FROM projects") == [(1,)]
    assert query(migrated_database, "SELECT role FROM memberships") == [("admin",)]

    with client_for(migrated_database, probe_app) as client:
        wrong = login(client, "first.admin", password + "x")
        assert wrong.status_code == 401
        ok = login(client, "first.admin", password)
        assert ok.status_code == 200
        membership = ok.json()["memberships"][0]
        assert membership["role"] == "admin"
        assert client.get(f"/v1/projects/{membership['project_id']}").status_code == 200


def test_bootstrap_closes_after_the_first_administrator(
    migrated_database, capsys, monkeypatch
):
    answers = iter([CHOSEN, CHOSEN])
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": next(answers))
    args = ["bootstrap", "--username", "first-admin", "--project-name", "One"]
    assert cli.main(args) == 0
    captured = capsys.readouterr()
    assert CHOSEN not in captured.out + captured.err
    assert "Password (shown once" not in captured.out

    answers = iter([CHOSEN, CHOSEN])
    second = cli.main(
        ["bootstrap", "--username", "second-admin", "--project-name", "Two"]
    )
    err = capsys.readouterr().err
    assert second == 1
    assert "bootstrap is closed" in err
    assert CHOSEN not in err
    assert query(migrated_database, "SELECT count(*) FROM principals") == [(1,)]
    assert query(migrated_database, "SELECT count(*) FROM projects") == [(1,)]


def test_concurrent_bootstrap_creates_exactly_one_administrator(migrated_database):
    async def race():
        engine = create_database_engine()
        factory = create_session_factory(engine)
        passwords = PasswordService(PasswordSettings())
        try:
            return await asyncio.gather(
                *(
                    create_first_administrator(
                        factory,
                        passwords,
                        username=f"racer-{index}",
                        password=CHOSEN,
                        project_name="Race",
                    )
                    for index in range(4)
                ),
                return_exceptions=True,
            )
        finally:
            await engine.dispose()

    results = asyncio.run(race())
    failures = [item for item in results if isinstance(item, BootstrapError)]
    assert len(failures) == 3
    assert query(migrated_database, "SELECT count(*) FROM principals") == [(1,)]


@pytest.mark.parametrize(
    "arguments",
    [
        ["--username", "ab", "--project-name", "P"],
        ["--username", "Has Space", "--project-name", "P"],
        ["--username", "valid-name", "--project-name", "   "],
        ["--username", "valid-name", "--project-name", "p" * 129],
    ],
)
def test_invalid_input_creates_nothing(
    migrated_database, capsys, arguments, monkeypatch
):
    monkeypatch.setattr(cli, "_stdout_is_interactive", lambda: True)
    assert cli.main(["bootstrap", *arguments, "--generate-password"]) == 1
    assert "error:" in capsys.readouterr().err
    assert query(migrated_database, "SELECT count(*) FROM principals") == [(0,)]
    assert query(migrated_database, "SELECT count(*) FROM projects") == [(0,)]


def test_weak_or_mismatched_passwords_create_nothing(
    migrated_database, capsys, monkeypatch
):
    args = ["bootstrap", "--username", "first-admin", "--project-name", "One"]
    for answers in (["short", "short"], [CHOSEN, CHOSEN + "x"]):
        queue = iter(answers)
        monkeypatch.setattr(
            cli.getpass, "getpass", lambda prompt="", queue=queue: next(queue)
        )
        assert cli.main(args) == 1
        err = capsys.readouterr().err
        assert "error:" in err
        assert "short" not in err and CHOSEN not in err
    assert query(migrated_database, "SELECT count(*) FROM principals") == [(0,)]


def test_set_password_replaces_it_and_ends_every_session(
    migrated_database, probe_app, capsys, monkeypatch
):
    monkeypatch.setattr(cli, "_stdout_is_interactive", lambda: True)
    assert (
        cli.main(
            [
                "bootstrap",
                "--username",
                "first-admin",
                "--project-name",
                "One",
                "--generate-password",
            ]
        )
        == 0
    )
    old = SHOWN.findall(capsys.readouterr().out)[0]
    with client_for(migrated_database, probe_app) as client:
        assert login(client, "first-admin", old).status_code == 200
        assert client.get("/v1/session").status_code == 200
        # Without its device cookie the browser is held against the account.
        client.cookies.delete("__Host-noinxtrace_device")
        for _ in range(5):
            assert (
                login(client, "first-admin", "synthetic-wrong-attempt-0002").status_code
                == 401
            )
        assert login(client, "first-admin", old).status_code == 429

        assert (
            cli.main(
                ["set-password", "--username", "First-Admin", "--generate-password"]
            )
            == 0
        )
        new = SHOWN.findall(capsys.readouterr().out)[0]
        assert new != old

        assert client.get("/v1/session").status_code == 401
        assert login(client, "first-admin", old).status_code == 401
        assert login(client, "first-admin", new).status_code == 200

    missing = cli.main(
        ["set-password", "--username", "nobody-here", "--generate-password"]
    )
    assert missing == 1
    assert "No such principal" in capsys.readouterr().err
