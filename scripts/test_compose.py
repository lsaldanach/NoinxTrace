"""Offline checks for the JSON-syntax Compose YAML. CI discovers these tests."""

import json
import re
import unittest
from pathlib import Path

from compose_secrets import SECRET_NAMES

ROOT = Path(__file__).resolve().parents[1]


class ComposeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # JSON syntax is accepted by Compose and needs only the stdlib parser.
        cls.config = json.loads(
            (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        )
        cls.services = cls.config["services"]

    def test_process_limits_in_base_and_overlays(self):
        expected = {"db": 200, "migrate": 100, "api": 200, "dashboard": 200}
        self.assertEqual(
            {name: service["pids_limit"] for name, service in self.services.items()},
            expected,
        )
        for overlay, added in (
            (
                "docker-compose.replicas.yml",
                {"api-replica": 200, "runner": 200, "entry": 100},
            ),
            ("docker-compose.provider.yml", {}),
        ):
            with self.subTest(overlay=overlay):
                services = json.loads((ROOT / overlay).read_text(encoding="utf-8"))[
                    "services"
                ]
                effective = {
                    name: {**self.services.get(name, {}), **services.get(name, {})}
                    for name in self.services.keys() | services.keys()
                }
                self.assertEqual(
                    {
                        name: service["pids_limit"]
                        for name, service in effective.items()
                    },
                    expected | added,
                )

    def test_loopback_ports_and_database_isolation(self):
        published = set()
        for name, service in self.services.items():
            self.assertNotIn("network_mode", service, name)
            for port in service.get("ports", []):
                self.assertRegex(port, r"^127\.0\.0\.1:[0-9]+:[0-9]+$")
                published.add(name)
        self.assertEqual(published, {"api", "dashboard"})
        self.assertTrue(self.config["networks"]["database"]["internal"])
        self.assertEqual(self.services["db"]["networks"], ["database"])
        self.assertEqual(self.services["migrate"]["networks"], ["database"])
        self.assertEqual(self.services["dashboard"]["networks"], ["web"])
        self.assertIn(
            "postgres_data:/var/lib/postgresql/data", self.services["db"]["volumes"]
        )
        self.assertIn("postgres_data", self.config["volumes"])

    def test_credentials_are_file_backed_and_scoped(self):
        secrets = self.config["secrets"]
        self.assertEqual(set(secrets), set(SECRET_NAMES))
        for name, spec in secrets.items():
            self.assertEqual(spec, {"file": f"./.compose-secrets/{name}"})
        credentials = re.compile(
            r"password|passwd|secret|pepper|token|key|credential|database_url|pgpass",
            re.IGNORECASE,
        )
        expected_mounts = {
            "db": {"postgres_password", "owner_password", "runtime_password"},
            "migrate": {"owner_password"},
            "api": {"runtime_password", "ingest_pepper"},
            "dashboard": set(),
        }
        for name, service in self.services.items():
            mounts = set(service.get("secrets", []))
            self.assertEqual(mounts, expected_mounts[name])
            self.assertNotIn("env_file", service, name)
            for key, value in service.get("environment", {}).items():
                if credentials.search(key):
                    self.assertTrue(key.endswith("_FILE"), key)
                    self.assertIn(
                        value, {f"/run/secrets/{mount}" for mount in mounts}, key
                    )
        self.assertEqual(
            self.services["api"]["environment"]["NOINXTRACE_DB_USER"],
            "noinxtrace_runtime",
        )
        self.assertEqual(
            self.services["migrate"]["environment"]["NOINXTRACE_DB_USER"],
            "noinxtrace_owner",
        )

    def test_only_the_migration_service_marks_the_compose_network(self):
        # app.seed accepts the service names api and db only with this marker.
        marker = "NOINXTRACE_COMPOSE_MIGRATE"
        for name, service in self.services.items():
            present = marker in service.get("environment", {})
            self.assertEqual(present, name == "migrate", name)
        self.assertEqual(self.services["migrate"]["environment"][marker], "1")

    def test_make_lists_targets_by_default_and_bootstraps_safely(self):
        makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
        self.assertIn("\n.DEFAULT_GOAL := help\n", makefile)
        described = set(re.findall(r"^([a-z-]+):.*## \S", makefile, re.MULTILINE))
        phony = re.search(r"^\.PHONY: (.+)$", makefile, re.MULTILINE)[1].split()
        self.assertEqual(described, set(phony))
        self.assertIn("\nADMIN ?= local-admin\n", makefile)
        self.assertIn("\nPROJECT ?= Local traces\n", makefile)
        recipe = re.search(r"^admin: ## .*\n\t(.+)$", makefile, re.MULTILINE)[1]
        self.assertIn("python -m app.cli bootstrap", recipe)
        # The shell gets the names as quoted variables, never as recipe text.
        self.assertIn('--username "$$NOINXTRACE_ADMIN_NAME"', recipe)
        self.assertIn('--project-name "$$NOINXTRACE_PROJECT_NAME"', recipe)
        self.assertNotRegex(recipe, r"\$\((ADMIN|PROJECT)\)")

    def test_make_ps_key_file_and_server_tests(self):
        makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
        self.assertIn("\t$(COMPOSE) ps -a\n", makefile)
        self.assertIn("\tsh scripts/test_server.sh\n", makefile)
        recipe = re.search(r"^key: ## .*\n\t(.+)$", makefile, re.MULTILINE)[1]
        # The path is only tested for emptiness in make and reaches the shell quoted.
        self.assertIn('--output "$$NOINXTRACE_NEW_KEY_FILE"', recipe)
        self.assertNotRegex(recipe.replace("$(if $(KEY_FILE),", ""), r"KEY_FILE\)")

    def test_healthchecks_and_start_order(self):
        image = self.services["migrate"]["image"]
        self.assertIn("${COMPOSE_PROJECT_NAME}", image)
        self.assertEqual(self.services["api"]["image"], image)
        self.assertEqual(
            self.services["migrate"]["depends_on"]["db"]["condition"], "service_healthy"
        )
        self.assertEqual(self.services["migrate"]["restart"], "no")
        self.assertEqual(
            self.services["api"]["depends_on"]["migrate"]["condition"],
            "service_completed_successfully",
        )
        self.assertEqual(
            self.services["dashboard"]["depends_on"]["api"]["condition"],
            "service_healthy",
        )
        self.assertTrue(
            any("/readyz" in arg for arg in self.services["api"]["healthcheck"]["test"])
        )
        for name, service in self.services.items():
            self.assertTrue(service["healthcheck"]["test"], name)
            self.assertIs(service["read_only"], True, name)
            self.assertIn("no-new-privileges:true", service["security_opt"], name)
