"""The server test script removes its own database container and keeps the status."""

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "test_server.sh"

# Stand-ins that log each call. They start no container and run no test.
DOCKER = r"""#!/bin/sh
echo "docker $*" >>"$LOG"
case $1 in
run)
    while [ $# -gt 0 ]; do
        [ "$1" = --cidfile ] && printf own-container >"$2"
        shift
    done
    exit "${RUN_STATUS:-0}" ;;
port) echo 127.0.0.1:40123 ;;
esac
"""
UV = r"""#!/bin/sh
echo "uv $* url=${NOINXTRACE_TEST_DATABASE_URL:-}" >>"$LOG"
[ "$1" != run ] || exit "${TEST_STATUS:-0}"
"""


@unittest.skipUnless(os.name == "posix", "needs a POSIX shell")
class ServerScriptTests(unittest.TestCase):
    def run_script(self, *args, **environment):
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "log"
            for name, body in (("docker", DOCKER), ("uv", UV)):
                path = Path(folder) / name
                path.write_text(body, encoding="ascii")
                path.chmod(path.stat().st_mode | stat.S_IXUSR)
            env = {
                key: value
                for key, value in os.environ.items()
                if key not in {"UV", "TEST_DB_PORT", "NOINXTRACE_TEST_DATABASE_URL"}
            }
            env |= {"PATH": folder + os.pathsep + env["PATH"], "LOG": str(log)}
            status = subprocess.run(
                [shutil.which("sh"), str(SCRIPT), *args],
                env=env | environment,
                capture_output=True,
                timeout=60,
                check=False,
            ).returncode
            return status, log.read_text(encoding="utf-8").splitlines()

    def test_success_and_failure_remove_the_container(self):
        for expected in (0, 7):
            with self.subTest(status=expected):
                status, calls = self.run_script("-k", "x", TEST_STATUS=str(expected))
                self.assertEqual(status, expected)
                self.assertEqual(calls[-1], "docker rm --force --volumes own-container")
                self.assertEqual(
                    calls[-2],
                    "uv run --no-sync pytest -k x url="
                    "postgresql+asyncpg://postgres@127.0.0.1:40123/postgres",
                )

    def test_a_container_that_cannot_start_is_removed(self):
        status, calls = self.run_script(RUN_STATUS="125", TEST_DB_PORT="5999")
        self.assertEqual(status, 125)
        self.assertIn("--publish 127.0.0.1:5999:5432", calls[-2])
        self.assertEqual(calls[-1], "docker rm --force --volumes own-container")


class ServerScriptTextTests(unittest.TestCase):
    def test_database_is_pinned_and_bound_to_loopback(self):
        text = SCRIPT.read_bytes().decode("ascii")
        self.assertNotIn("\r", text)
        self.assertIn('"$root/docker-compose.yml"', text)
        self.assertNotRegex(text, r"sha256:[0-9a-f]{64}")
        self.assertIn('--publish "127.0.0.1:${TEST_DB_PORT:-}:5432"', text)


if __name__ == "__main__":
    unittest.main()
