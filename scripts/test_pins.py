"""Offline checks that versions pinned in more than one file stay equal."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
POSTGRES = r"\bpostgres:[\w.-]+@sha256:[0-9a-f]{64}"


def read(*parts):
    return ROOT.joinpath(*parts).read_text(encoding="utf-8")


class PinTests(unittest.TestCase):
    def test_ci_tests_against_the_compose_postgres_image(self):
        compose = set(re.findall(POSTGRES, read("docker-compose.yml")))
        ci = set(re.findall(POSTGRES, read(".github", "workflows", "ci.yml")))
        self.assertEqual(len(compose), 1, compose)
        self.assertEqual(ci, compose)

    def test_uv_version_is_the_same_everywhere(self):
        found = {}
        for path in WORKFLOWS:
            text = path.read_text(encoding="utf-8")
            versions = re.findall(
                r"uses: astral-sh/setup-uv@.*\n\s+with:\n\s+version: '([^']+)'", text
            )
            # Every setup-uv step must pin a version.
            self.assertEqual(len(versions), text.count("astral-sh/setup-uv@"), path)
            for index, version in enumerate(versions):
                found[f"{path.name} step {index + 1}"] = version
        for project in ("apps/server", "packages/sdk"):
            pins = re.findall(r'"uv_build==([^"]+)"', read(project, "pyproject.toml"))
            self.assertEqual(len(pins), 1, project)
            found[f"{project} uv_build"] = pins[0]
        images = re.findall(
            r"ghcr\.io/astral-sh/uv:([^@\s]+)@sha256:",
            read("apps", "server", "Dockerfile"),
        )
        self.assertEqual(len(images), 1, images)
        found["server Dockerfile"] = images[0]
        self.assertEqual(len(set(found.values())), 1, found)


if __name__ == "__main__":
    unittest.main()
