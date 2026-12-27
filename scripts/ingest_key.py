"""Manage project ingest keys through a local administrator session."""

import argparse
import os
import re
import stat
import sys
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

from local_api import (
    DEFAULT_URL,
    ApiError,
    CommandError,
    LocalApi,
    api_target,
    signed_in,
)

DEFAULT_OUTPUT = Path(__file__).resolve().parents[1] / ".compose-secrets" / "ingest.key"
DEFAULT_DAYS = 7
PUBLIC_ID = re.compile(r"[0-9a-f]{32}")
UNKNOWN = "Key creation outcome is unknown. Run list before trying again."


def select_project(session: dict, selector: str | None) -> tuple[UUID, str]:
    memberships = session.get("memberships")
    if not isinstance(memberships, list):
        raise CommandError("The API did not return project memberships.")
    projects = []
    for item in memberships:
        if isinstance(item, dict) and item.get("role") == "admin":
            try:
                project_id = UUID(item["project_id"])
                name = item["name"]
            except (KeyError, ValueError, TypeError, AttributeError):
                raise CommandError(
                    "Invalid project metadata from the local API."
                ) from None
            if not isinstance(name, str):
                raise CommandError("Invalid project metadata from the local API.")
            projects.append((project_id, name))
    if selector is not None:
        try:
            project_id = UUID(selector)
        except ValueError:
            matches = [project for project in projects if project[1] == selector]
        else:
            matches = [project for project in projects if project[0] == project_id]
        if len(matches) != 1:
            raise CommandError(
                "Choose a project you administer by exact name or UUID. Use UUID for duplicate names."
            )
        return matches[0]
    if not projects:
        raise CommandError("This account does not administer any project.")
    if len(projects) == 1:
        return projects[0]
    for index, (project_id, name) in enumerate(projects, 1):
        print(f"{index}. {name!a} ({project_id})")
    choice = input("Project number: ").strip()
    if (
        len(choice) <= len(str(len(projects)))
        and choice.isascii()
        and choice.isdecimal()
    ):
        index = int(choice)
        if 1 <= index <= len(projects):
            return projects[index - 1]
    raise CommandError("Invalid project number.")


def parse_public_id(value: object) -> str:
    if not isinstance(value, str) or not PUBLIC_ID.fullmatch(value):
        raise CommandError("Expected a public identifier of 32 lowercase hex digits.")
    return value


def timestamp(value: object) -> str:
    if not isinstance(value, str) or len(value) > 40:
        raise CommandError("Invalid key timestamp from the local API.")
    try:
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            return parsed.isoformat()
    except ValueError:
        pass
    raise CommandError("Invalid key timestamp from the local API.")


def reserve_file(path: Path, *, default: bool) -> int:
    parent = path.parent
    try:
        if default:
            parent.mkdir(mode=0o700, exist_ok=True)
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or (
            os.name == "nt"
            and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise CommandError("Use a real directory for the key file.")
        if os.name == "posix" and (
            info.st_uid != os.getuid() or info.st_mode & (0o077 if default else 0o022)
        ):
            raise CommandError("Use a directory you own with restricted permissions.")
        if os.name == "nt":
            # Python 3.13 added os.path.isreserved and 3.15 drops the Path method.
            if hasattr(os.path, "isreserved"):
                reserved = os.path.isreserved(path)
            else:
                reserved = path.is_reserved()
            if reserved or ":" in path.name:
                raise CommandError("Use a regular Windows filename for the key file.")
        return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise CommandError(
            "The key file already exists. Choose a new --output path."
        ) from None
    except OSError:
        raise CommandError("Could not reserve a new key file.") from None


def issue_key(api: LocalApi, route: str, expires_at: datetime) -> dict:
    try:
        return api.request("POST", route, 201, {"expires_at": expires_at.isoformat()})
    except ApiError as error:
        if error.status >= 500 and not (error.status == 503 and error.retryable):
            raise CommandError(UNKNOWN) from None
        raise
    except (CommandError, KeyboardInterrupt):
        raise CommandError(UNKNOWN) from None


def write_key(stream, key: str) -> None:
    stream.write(key + "\n")
    stream.flush()
    os.fsync(stream.fileno())


def create_key(
    api: LocalApi, route: str, expiry: datetime, output: Path | None
) -> None:
    path = output if output is not None else DEFAULT_OUTPUT
    fd = reserve_file(path, default=output is None)
    public_id = None
    saved = False
    try:
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            if os.name == "posix":
                os.fchmod(stream.fileno(), 0o600)
            issued = issue_key(api, route, expiry)
            try:
                public_id = parse_public_id(issued.get("public_id"))
            except CommandError:
                raise CommandError(UNKNOWN) from None
            key = issued.get("key")
            if not isinstance(key, str) or not re.fullmatch(
                rf"nxt_{public_id}_[0-9a-f]{{64}}", key
            ):
                raise CommandError("The API did not return a usable key.")
            expires_at = timestamp(issued.get("expires_at"))
            write_key(stream, key)
        saved = True
    except OSError:
        raise CommandError("Could not write the key file.") from None
    finally:
        if not saved:
            try:
                if public_id is not None:
                    api.request("POST", f"{route}/{public_id}/revoke", 200)
                    print(f"Revoked unsaved key {public_id}.", file=sys.stderr)
            except (CommandError, KeyboardInterrupt):
                print(
                    f"Could not confirm revocation of {public_id}. Run list and revoke it.",
                    file=sys.stderr,
                )
            finally:
                try:
                    path.unlink()
                except OSError:
                    print("Could not remove the incomplete key file.", file=sys.stderr)
    display_path = str(path)
    print(
        f"Key file: {display_path if display_path.isprintable() else ascii(display_path)}"
    )
    print(f"Public ID: {public_id}\nExpires: {expires_at}")


def list_keys(api: LocalApi, route: str) -> None:
    keys = api.request("GET", route, 200).get("keys")
    if not isinstance(keys, list):
        raise CommandError("The API did not return a key list.")
    if not keys:
        print("No ingest keys.")
    for item in keys:
        if not isinstance(item, dict):
            raise CommandError("Invalid key metadata from the local API.")
        public_id = parse_public_id(item.get("public_id"))
        times = []
        for field in (
            "created_at",
            "expires_at",
            "last_used_at",
            "revoked_at",
            "rotated_at",
        ):
            value = item.get(field)
            times.append(f"{field}={timestamp(value) if value is not None else '-'}")
        print(public_id, *times)


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(
        description="Manage ingest keys on the local stack. Requires an interactive terminal.",
        epilog="On Windows, 0600 does not restrict ACLs. Use a directory with private ACLs.",
    )
    commands = cli.add_subparsers(dest="command", required=True)
    for command in ("create", "list", "revoke"):
        sub = commands.add_parser(command)
        sub.add_argument(
            "--api-url", default=DEFAULT_URL, help=f"local API (default: {DEFAULT_URL})"
        )
        sub.add_argument("--project", help="exact project name or UUID")
        if command == "create":
            sub.add_argument(
                "--days",
                type=int,
                default=DEFAULT_DAYS,
                help=f"days until expiry (default: {DEFAULT_DAYS})",
            )
            sub.add_argument(
                "--output",
                type=Path,
                help="new key file (default: .compose-secrets/ingest.key)",
            )
        elif command == "revoke":
            sub.add_argument("public_id", help="public key identifier")
    return cli


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        api = LocalApi(api_target(args.api_url))
        if args.command == "revoke":
            public_id = parse_public_id(args.public_id)
        if args.command == "create":
            if args.days < 1:
                raise CommandError("Choose a positive number of days.")
            try:
                expiry = datetime.now(timezone.utc) + timedelta(days=args.days)
            except OverflowError:
                raise CommandError(
                    "The requested expiration is outside the calendar."
                ) from None
        with signed_in(api) as session:
            project_id, name = select_project(session, args.project)
            route = f"/v1/projects/{project_id}/ingest-keys"
            print(f"Project: {name!a} ({project_id})")
            if args.command == "create":
                create_key(api, route, expiry, args.output)
            elif args.command == "list":
                list_keys(api, route)
            else:
                api.request("POST", f"{route}/{public_id}/revoke", 200)
                print(f"Revoked {public_id}.")
    except CommandError as error:
        print(error, file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("Cancelled.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
