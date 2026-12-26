"""Account and project administration from the host."""

import asyncio
import re
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import create_async_engine

from app import cli
from app.core.authorization import Role
from app.core.bootstrap import BootstrapError, disable_user, remove_member, set_role
from app.db.session import create_database_engine, create_session_factory

# Synthetic values for tests only.
ORIGIN = "https://dashboard.test"
CHOSEN = "synthetic-chosen-passphrase-7"
REFUSED = "last enabled administrator"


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


@pytest.fixture
def host(migrated_database, monkeypatch, capsys):
    """Run a command and return its exit status, output and error output."""
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": CHOSEN)

    def run(*arguments):
        code = cli.main(list(arguments))
        captured = capsys.readouterr()
        assert CHOSEN not in captured.out + captured.err
        return code, captured.out, captured.err

    return run


@pytest.fixture
def project(host, migrated_database):
    arguments = ["--username", "first-admin", "--project-name", "One"]
    assert host("bootstrap", *arguments)[0] == 0
    return str(query(migrated_database, "SELECT id FROM projects")[0][0])


def add(host, username, project_id, role):
    return host(
        "add-user",
        "--username",
        username,
        "--project-id",
        project_id,
        "--role",
        role,
    )


def roles(url, username):
    rows = query(
        url,
        "SELECT m.role FROM memberships m JOIN principals p ON p.id = m.principal_id"
        " WHERE p.username = :u ORDER BY m.role",
        u=username,
    )
    return [row[0] for row in rows]


def browser(probe_app):
    app = probe_app(engine=create_database_engine())
    return TestClient(
        app,
        base_url="https://dashboard.test",
        raise_server_exceptions=False,
        client=("203.0.113.9", 50000),
    )


def login(client, username):
    return client.post(
        "/v1/session",
        json={"username": username, "password": CHOSEN},
        headers={"Origin": ORIGIN},
    )


def test_add_user_creates_the_account_and_membership_together(
    host, project, migrated_database, probe_app
):
    code, out, _ = add(host, "Team.Mate", project, "viewer")
    assert (code, out) == (0, "Created viewer team.mate.\n")
    assert roles(migrated_database, "team.mate") == ["viewer"]
    with browser(probe_app) as client:
        assert login(client, "team.mate").status_code == 200
        assert client.get(f"/v1/projects/{project}").json()["role"] == "viewer"

    code, _, err = add(host, "TEAM.MATE", project, "admin")
    assert code == 1 and "already exists" in err
    code, _, err = add(host, "other-mate", str(uuid4()), "admin")
    assert code == 1 and "No such project" in err
    code, _, err = add(host, "no", project, "admin")
    assert code == 1 and "Username must be" in err
    assert query(migrated_database, "SELECT count(*) FROM principals") == [(2,)]
    assert roles(migrated_database, "team.mate") == ["viewer"]


def test_create_project_and_role_changes_apply_to_the_next_request(
    host, project, migrated_database, probe_app
):
    assert add(host, "team-mate", project, "viewer")[0] == 0
    code, out, _ = host("create-project", "--name", " Two ", "--admin", "Team-Mate")
    assert code == 0
    second = re.fullmatch(r"Created project (\S+)\.\n", out)[1]
    assert str(UUID(second)) == second
    assert query(
        migrated_database, "SELECT name FROM projects WHERE id = :i", i=UUID(second)
    ) == [("Two",)]

    member = ["--username", "team-mate", "--project-id", project]
    with browser(probe_app) as client:
        assert login(client, "team-mate").status_code == 200
        keys = f"/v1/projects/{project}/ingest-keys"
        assert client.get(keys).status_code == 403
        assert host("set-role", *member, "--role", "admin")[0] == 0
        assert client.get(keys).status_code == 200
        assert host("set-role", *member, "--role", "viewer")[0] == 0
        assert client.get(keys).status_code == 403
        assert host("remove-member", *member)[0] == 0
        assert client.get(f"/v1/projects/{project}").status_code == 403
        # set-role also adds an existing account back.
        assert host("set-role", *member, "--role", "operator")[0] == 0
        assert client.get(f"/v1/projects/{project}").json()["role"] == "operator"

        # team-mate is the only administrator of the second project, and becomes
        # the only one of the first once first-admin is disabled.
        assert host("set-role", *member, "--role", "admin")[0] == 0
        assert host("disable-user", "--username", "first-admin")[0] == 0
        code, _, err = host("disable-user", "--username", "team-mate")
        assert code == 1 and REFUSED in err
        assert client.get("/v1/session").status_code == 200

    code, _, err = host(
        "remove-member", "--username", "nobody", "--project-id", project
    )
    assert code == 1 and "No such principal" in err
    code, _, err = host(
        "remove-member", "--username", "first-admin", "--project-id", second
    )
    assert code == 1 and "not a member" in err


def test_disable_ends_sessions_and_enable_does_not_restore_them(
    host, project, migrated_database, probe_app
):
    assert add(host, "team-mate", project, "operator")[0] == 0
    with browser(probe_app) as client:
        assert login(client, "team-mate").status_code == 200
        assert host("disable-user", "--username", "Team-Mate")[0] == 0
        assert client.get("/v1/session").status_code == 401
        assert login(client, "team-mate").status_code == 401
        assert host("disable-user", "--username", "team-mate")[0] == 0

        code, out, _ = host("users")
        assert code == 0
        assert out.splitlines() == [
            "Username\tState\tProject ID\tProject\tRole",
            f"first-admin\tenabled\t{project}\tOne\tadmin",
            f"team-mate\tdisabled\t{project}\tOne\toperator",
        ]
        assert "argon2" not in out

        assert host("enable-user", "--username", "team-mate")[0] == 0
        assert client.get("/v1/session").status_code == 401
        assert login(client, "team-mate").status_code == 200

    assert (
        host("remove-member", "--username", "team-mate", "--project-id", project)[0]
        == 0
    )
    assert "team-mate\tenabled\t-\t-\t-" in host("users")[1]


def test_the_last_enabled_administrator_stays(host, project, migrated_database):
    member = ["--username", "first-admin", "--project-id", project]
    refusals = (
        ["set-role", *member, "--role", "operator"],
        ["remove-member", *member],
        ["disable-user", "--username", "first-admin"],
    )
    for arguments in refusals:
        code, _, err = host(*arguments)
        assert code == 1 and REFUSED in err
    assert host("set-role", *member, "--role", "admin")[0] == 0
    assert roles(migrated_database, "first-admin") == ["admin"]

    # A disabled administrator does not count.
    assert add(host, "second-admin", project, "admin")[0] == 0
    assert host("disable-user", "--username", "second-admin")[0] == 0
    for arguments in refusals:
        code, _, err = host(*arguments)
        assert code == 1 and REFUSED in err
    # Demoting or removing the disabled one takes no enabled administrator away.
    assert (
        host(
            "set-role",
            "--username",
            "second-admin",
            "--project-id",
            project,
            "--role",
            "viewer",
        )[0]
        == 0
    )
    code, _, err = host("create-project", "--name", "P", "--admin", "second-admin")
    assert code == 1 and "disabled" in err


@pytest.mark.parametrize("operation", ["demote", "remove", "disable"])
def test_concurrent_runs_cannot_both_take_the_last_administrators(
    host, project, migrated_database, operation
):
    assert add(host, "second-admin", project, "admin")[0] == 0
    project_id = UUID(project)

    async def race():
        engine = create_database_engine()
        factory = create_session_factory(engine)

        def act(username):
            if operation == "demote":
                return set_role(
                    factory,
                    username=username,
                    project_id=project_id,
                    role=Role.VIEWER,
                )
            if operation == "remove":
                return remove_member(factory, username=username, project_id=project_id)
            return disable_user(factory, username=username)

        try:
            return await asyncio.gather(
                act("first-admin"), act("second-admin"), return_exceptions=True
            )
        finally:
            await engine.dispose()

    results = asyncio.run(race())
    assert sorted(type(item).__name__ for item in results) == [
        BootstrapError.__name__,
        "NoneType",
    ]
    assert query(
        migrated_database,
        "SELECT count(*) FROM memberships m JOIN principals p ON p.id = m.principal_id"
        " WHERE m.role = 'admin' AND p.disabled_at IS NULL",
    ) == [(1,)]
