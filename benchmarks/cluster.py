"""A throwaway PostgreSQL 16 cluster on loopback, owned and removed by the harness."""

import os
import secrets
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path
from typing import Self


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Cluster:
    def __init__(self, pg_bin: str | None) -> None:
        self._bin = pg_bin or os.environ.get("NOINXTRACE_PG_BIN")
        self.password = secrets.token_hex(24)
        self.port = free_port()

    def _tool(self, name: str) -> str:
        path = shutil.which(name, path=self._bin)
        if path is None:
            raise SystemExit(
                f"{name} not found; pass --pg-bin or set NOINXTRACE_PG_BIN"
            )
        return path

    def _run(self, *command: str) -> None:
        # pg_ctl's server child inherits pipes, so nothing here may capture them.
        subprocess.run(
            command,
            check=True,
            timeout=120,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def __enter__(self) -> Self:
        version = subprocess.check_output(
            [self._tool("pg_ctl"), "--version"], text=True, timeout=30
        )
        if " 16." not in version:
            raise SystemExit("PostgreSQL 16 is required")
        self.directory = Path(tempfile.mkdtemp(prefix="noinxtrace-bench-pg-"))
        try:
            password_file = self.directory / "password"
            password_file.write_text(self.password, encoding="ascii")
            self.data = self.directory / "data"
            self._run(
                self._tool("initdb"),
                f"--pgdata={self.data}",
                "--username=postgres",
                f"--pwfile={password_file}",
                "--auth=scram-sha-256",
                "--encoding=UTF8",
                "--no-locale",
            )
            password_file.unlink()
            self.start()
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def start(self) -> None:
        options = f"-p {self.port} -c listen_addresses=127.0.0.1"
        if os.name != "nt":
            options += f" -k {self.directory}"
        self._run(
            self._tool("pg_ctl"),
            "start",
            f"--pgdata={self.data}",
            f"--log={self.directory / 'server.log'}",
            "--options",
            options,
            "--wait",
        )

    def stop(self, mode: str = "fast") -> None:
        self._run(
            self._tool("pg_ctl"),
            "stop",
            f"--pgdata={self.data}",
            f"--mode={mode}",
            "--wait",
        )

    def url(self, user: str, password: str, database: str) -> str:
        return (
            f"postgresql+asyncpg://{user}:{password}@127.0.0.1:{self.port}/{database}"
        )

    def __exit__(self, *_) -> None:
        try:
            if (self.directory / "data" / "postmaster.pid").exists():
                self.stop("immediate")
        finally:
            shutil.rmtree(self.directory, ignore_errors=True)
