"""Provision private Compose inputs without printing or replacing credentials."""

import os
import secrets
import stat
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

SECRET_NAMES = (
    "postgres_password",
    "owner_password",
    "runtime_password",
    "ingest_pepper",
)


def ensure_private(path: Path, kind: int, mode: int, uid: int) -> None:
    info = path.lstat()
    if (
        stat.S_IFMT(info.st_mode) != kind
        or stat.S_IMODE(info.st_mode) != mode
        or info.st_uid != uid
    ):
        raise ValueError(f"{path.name} must be owned by you with mode {mode:04o}")


def provision(directory: Path, uid: int) -> None:
    directory.mkdir(mode=0o700, exist_ok=True)
    ensure_private(directory, stat.S_IFDIR, 0o700, uid)
    for name in SECRET_NAMES:
        path = directory / name
        if not path.exists():
            with NamedTemporaryFile(dir=directory) as temporary:
                temporary.write(secrets.token_hex(32).encode("ascii"))
                temporary.flush()
                os.fsync(temporary.fileno())
                try:
                    os.link(temporary.name, path)
                except FileExistsError:
                    # Another invocation finished provisioning this file first.
                    pass
        ensure_private(path, stat.S_IFREG, 0o600, uid)


def main() -> int:
    if os.name != "posix" or os.getuid() == 0:
        print("Run as a non-root user on a POSIX filesystem", file=sys.stderr)
        return 1
    try:
        provision(Path(__file__).resolve().parents[1] / ".compose-secrets", os.getuid())
    except (OSError, ValueError) as error:
        print(f"Could not provision Compose secrets: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
