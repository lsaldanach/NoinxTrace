"""Offline checks for the optional provider Compose file."""

import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SECRET = "replay_openai_api_key"
MODELS = "NOINXTRACE_REPLAY_OPENAI_MODELS"


def load(name):
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


class ProviderComposeTests(unittest.TestCase):
    def test_overlay_adds_only_the_api_secret_and_required_model_list(self):
        config = load("docker-compose.provider.yml")
        self.assertEqual(set(config), {"services", "secrets"})
        self.assertEqual(
            config["secrets"], {SECRET: {"file": f"./.compose-secrets/{SECRET}"}}
        )
        self.assertEqual(set(config["services"]), {"api"})
        api = config["services"]["api"]
        self.assertEqual(set(api), {"environment", "secrets"})
        self.assertEqual(api["secrets"], [SECRET])
        environment = api["environment"]
        self.assertEqual(
            set(environment), {MODELS, "NOINXTRACE_REPLAY_OPENAI_API_KEY_FILE"}
        )
        self.assertEqual(
            environment["NOINXTRACE_REPLAY_OPENAI_API_KEY_FILE"],
            f"/run/secrets/{SECRET}",
        )
        self.assertRegex(environment[MODELS], r"^\$\{" + MODELS + r":\?[^}]+\}$")

    def test_base_and_replica_files_do_not_enable_outbound_calls(self):
        for name in ("docker-compose.yml", "docker-compose.replicas.yml"):
            config = load(name)
            self.assertNotIn(SECRET, config.get("secrets", {}))
            for service in config["services"].values():
                self.assertNotIn(SECRET, service.get("secrets", []))
                self.assertFalse(
                    any(
                        key.startswith("NOINXTRACE_REPLAY_OPENAI_")
                        for key in service.get("environment", {})
                    )
                )
