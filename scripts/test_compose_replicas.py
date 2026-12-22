"""Offline checks for the optional replica Compose file. CI discovers these tests."""

import asyncio
import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


class ReplicaComposeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = load("docker-compose.yml")["services"]
        cls.override = load("docker-compose.replicas.yml")
        cls.services = cls.override["services"]

    def test_adds_one_replica_one_runner_and_one_entry(self):
        self.assertEqual(set(self.override), {"services"})
        self.assertEqual(set(self.services), {"api", "api-replica", "runner", "entry"})
        self.assertNotIn("api-replica", self.base)
        # The single migration owner stays the base service.
        for name, service in self.services.items():
            self.assertNotIn("container-migrate.py", json.dumps(service), name)
        self.assertEqual(
            self.services["runner"]["command"],
            ["python", "-m", "app.evaluation.worker"],
        )

    def test_both_api_containers_share_configuration(self):
        primary = self.base["api"]["environment"] | self.services["api"]["environment"]
        self.assertEqual(set(self.services["api"]), {"environment"})
        self.assertEqual(self.services["api-replica"]["environment"], primary)
        self.assertEqual(primary["NOINXTRACE_EVALUATION_AUTOSTART"], "false")

    def test_exposure_and_secrets_stay_minimal(self):
        for name in ("api-replica", "runner", "entry"):
            service = self.services[name]
            self.assertTrue(service["read_only"], name)
            self.assertEqual(service["cap_drop"], ["ALL"], name)
            self.assertNotIn("network_mode", service, name)
        self.assertEqual(self.services["entry"]["ports"], ["127.0.0.1:8002:8002"])
        self.assertNotIn("ports", self.services["api-replica"])
        self.assertNotIn("ports", self.services["runner"])
        self.assertNotIn("secrets", self.services["entry"])
        self.assertEqual(self.services["entry"]["networks"], ["web"])
        self.assertEqual(self.services["runner"]["networks"], ["database"])
        self.assertEqual(self.services["runner"]["secrets"], ["runtime_password"])
        for name in ("api-replica", "runner"):
            environment = self.services[name]["environment"]
            self.assertEqual(environment["NOINXTRACE_DB_USER"], "noinxtrace_runtime")

    def test_entry_alternates_and_skips_a_refusing_backend(self):
        spec = importlib.util.spec_from_file_location(
            "replica_entry", ROOT / "compose" / "replica_entry.py"
        )
        entry = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(entry)

        def named(label):
            async def serve(reader, writer):
                await reader.read(1)
                writer.write(label)
                writer.close()

            return serve

        async def exercise():
            servers = [
                await asyncio.start_server(named(label), "127.0.0.1", 0)
                for label in (b"a", b"b")
            ]
            backends = [s.sockets[0].getsockname()[:2] for s in servers]
            front = await asyncio.start_server(
                entry.handler(backends), "127.0.0.1", 0
            )

            async def call():
                reader, writer = await asyncio.open_connection(
                    *front.sockets[0].getsockname()[:2]
                )
                writer.write(b"x")
                answer = await asyncio.wait_for(reader.read(), timeout=10)
                writer.close()
                return answer

            try:
                self.assertEqual([await call() for _ in range(4)], [b"a", b"b"] * 2)
                servers[0].close()
                await servers[0].wait_closed()
                self.assertEqual([await call() for _ in range(2)], [b"b"] * 2)
            finally:
                for server in (*servers, front):
                    server.close()

        asyncio.run(exercise())


if __name__ == "__main__":
    unittest.main()
