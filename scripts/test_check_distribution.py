"""Tests for check_distribution.py with small synthetic archives."""

import base64
import gzip
import hashlib
import io
import sys
import tarfile
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path
from unittest import mock

import check_distribution as checker

ROOT = Path(__file__).resolve().parents[1]
VERSION = "1.2.3"
INFO = f"noinxtrace-{VERSION}.dist-info"
TOP = f"noinxtrace-{VERSION}"
METADATA = f"""Metadata-Version: 2.4
Name: noinxtrace
Version: {VERSION}
Summary: Python SDK for NoinxTrace
Keywords: agents,llm,observability,telemetry,tracing
Author: NoinxTrace maintainers
Classifier: Development Status :: 3 - Alpha
Classifier: Intended Audience :: Developers
Classifier: Programming Language :: Python :: 3
Classifier: Programming Language :: Python :: 3 :: Only
Classifier: Programming Language :: Python :: 3.10
Classifier: Programming Language :: Python :: 3.11
Classifier: Programming Language :: Python :: 3.12
Classifier: Programming Language :: Python :: 3.13
Classifier: Topic :: Software Development :: Libraries :: Python Modules
Classifier: Topic :: System :: Monitoring
Project-URL: Homepage, https://github.com/lsaldanach/NoinxTrace
Project-URL: Documentation, https://github.com/lsaldanach/NoinxTrace/tree/main/docs
Project-URL: Source, https://github.com/lsaldanach/NoinxTrace
Project-URL: Issues, https://github.com/lsaldanach/NoinxTrace/issues
Project-URL: Changelog, https://github.com/lsaldanach/NoinxTrace/blob/main/CHANGELOG.md
License-Expression: Apache-2.0
License-File: LICENSE
Requires-Python: >=3.10
Requires-Dist: langchain-core>=1.4.7 ; python_full_version >= '3.11' and extra == 'langchain'
Requires-Dist: langgraph>=1.2.14 ; python_full_version >= '3.11' and extra == 'langchain'
Requires-Dist: litellm>=1.108.3 ; python_full_version >= '3.11' and extra == 'litellm'
Provides-Extra: langchain
Provides-Extra: litellm
Description-Content-Type: text/markdown

readme
""".encode()
WHEEL = b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
RECORD = f"{INFO}/RECORD"


def record(files):
    rows = []
    for name, data in files.items():
        if name.endswith("/") or name == RECORD:
            continue
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest())
        rows.append(f"{name},sha256={digest.rstrip(b'=').decode()},{len(data)}")
    return "\n".join([*rows, f"{RECORD},,"]).encode() + b"\n"


@unittest.skipUnless(sys.version_info >= (3, 11), "tomllib needs 3.11")
class DistributionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "checkout"
        self.dist = Path(directory.name) / "dist"
        self.dist.mkdir()
        sources = {
            "LICENSE": b"synthetic license\n",
            "CHANGELOG.md": f"## [{VERSION}]\n".encode(),
            "packages/sdk/pyproject.toml": f'version = "{VERSION}"\n'.encode(),
            "packages/sdk/README.md": b"readme\n",
            "packages/sdk/noinxtrace/__init__.py": b"VALUE = 1\n",
        }
        for name, data in sources.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.wheel = {
            "noinxtrace/__init__.py": b"VALUE = 1\n",
            f"{INFO}/licenses/LICENSE": b"synthetic license\n",
            f"{INFO}/METADATA": METADATA,
            f"{INFO}/WHEEL": WHEEL,
        }
        self.sdist = {
            f"{TOP}/PKG-INFO": METADATA,
            f"{TOP}/LICENSE": b"synthetic license\n",
            f"{TOP}/pyproject.toml.orig": f'version = "{VERSION}"\n'.encode(),
            # The rewritten copy: same values, other spelling.
            f"{TOP}/pyproject.toml": f"version = '{VERSION}'\n".encode(),
            f"{TOP}/README.md": b"readme\n",
            f"{TOP}/noinxtrace/__init__.py": b"VALUE = 1\n",
        }

    def write(self, links=(), directories=(), duplicate=None, owner="", tail=b""):
        wheel = self.dist / f"noinxtrace-{VERSION}-py3-none-any.whl"
        files = {RECORD: record(self.wheel)} | self.wheel
        with warnings.catch_warnings(), zipfile.ZipFile(wheel, "w") as archive:
            warnings.simplefilter("ignore")  # zipfile warns about duplicates
            for name, data in files.items():
                archive.writestr(name, data)
            if duplicate:
                archive.writestr(duplicate, files[duplicate])
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            entries = list(self.sdist.items())
            if duplicate:
                entries.append((f"{TOP}/{duplicate}", b"VALUE = 1\n"))
            for name, data in entries:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.uname = owner
                archive.addfile(info, io.BytesIO(data))
            for name in directories:
                info = tarfile.TarInfo(name)
                info.type = tarfile.DIRTYPE
                archive.addfile(info)
            for name in links:
                info = tarfile.TarInfo(name)
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                archive.addfile(info)
        with (
            (self.dist / f"{TOP}.tar.gz").open("wb") as file,
            gzip.GzipFile(filename="", mode="wb", fileobj=file) as packed,
        ):
            packed.write(buffer.getvalue() + tail)

    def problems(self, tag=None, **options):
        self.write(**options)
        return "\n".join(checker.check(self.dist, self.root, tag))

    def test_accepts_the_expected_pair(self):
        self.assertEqual(self.problems(tag=f"v{VERSION}"), "")
        (self.dist / ".gitignore").write_bytes(b"*")
        self.assertEqual(self.problems(), "")

    def test_rejects_traversal_and_absolute_paths(self):
        for name in ("noinxtrace/../../evil.py", "/evil.py", "C:/evil.py"):
            for files in (self.wheel, self.sdist):
                with self.subTest(name=name, sdist=files is self.sdist):
                    files[name] = b""
                    self.assertIn("unsafe path", self.problems())
                    del files[name]

    def test_rejects_backslash_paths_in_the_sdist(self):
        # zipfile rewrites backslashes on Windows, so only the tar case is stable.
        self.sdist[f"{TOP}\\evil.py"] = b""
        self.assertIn("unsafe path", self.problems())

    def test_rejects_links(self):
        found = self.problems(links=[f"{TOP}/noinxtrace/link.py"])
        self.assertIn("special file", found)

    def test_rejects_extra_files(self):
        for name in (
            "tests/test_secret.py",
            ".env",
            "noinxtrace/.env",
            "noinxtrace/__pycache__/__init__.cpython-313.pyc",
            "noinxtrace/injected.py",
        ):
            with self.subTest(name=name):
                self.wheel[name] = b"synthetic"
                self.sdist[f"{TOP}/{name}"] = b"synthetic"
                found = self.problems()
                self.assertEqual(found.count("unexpected file"), 2)
                del self.wheel[name], self.sdist[f"{TOP}/{name}"]

    def test_rejects_missing_or_changed_files(self):
        del self.wheel[f"{INFO}/licenses/LICENSE"]
        self.sdist[f"{TOP}/noinxtrace/__init__.py"] = b"VALUE = 2\n"
        found = self.problems()
        self.assertIn("missing file", found)
        self.assertIn("differs from the source", found)

    def test_rejects_a_changed_build_configuration(self):
        name = f"{TOP}/pyproject.toml"
        for data in (self.sdist[name] + b'[build-system]\nrequires = ["evil"]\n', b"="):
            with self.subTest(data=data):
                self.sdist[name] = data
                self.assertIn("does not match the project", self.problems())

    def test_rejects_other_versions_and_dependencies(self):
        self.wheel[f"{INFO}/METADATA"] = METADATA.replace(b"1.2.3", b"9.9.9")
        self.sdist[f"{TOP}/PKG-INFO"] = METADATA.replace(
            b"Provides-Extra: langchain",
            b"Requires-Dist: evil\nProvides-Extra: langchain",
        )
        found = self.problems()
        self.assertIn(f"expected Version: {VERSION}", found)
        self.assertIn("unexpected dependencies", found)

    def test_rejects_langchain_dependencies_without_python_marker(self):
        self.wheel[f"{INFO}/METADATA"] = METADATA.replace(
            b"python_full_version >= '3.11' and extra == 'langchain'",
            b"extra == 'langchain'",
        )
        self.assertIn("unexpected dependencies", self.problems())

    def test_rejects_local_paths(self):
        for folder in (self.root, Path.home()):
            with self.subTest(folder=folder):
                self.wheel[f"{INFO}/WHEEL"] = WHEEL + folder.as_posix().encode()
                self.assertIn("contains a local path", self.problems())

    def test_rejects_a_record_that_does_not_match(self):
        good = record(self.wheel)
        first = good.split(b"\n")[0]
        for data in (
            b"",
            good.replace(first + b"\n", b""),
            good.replace(b"sha256=", b"sha256=A", 1),
            good.replace(first, first + b"0"),
            good + first + b"\n",
            good + b"evil.py,,\n",
        ):
            with self.subTest(data=data[:40]):
                self.wheel[RECORD] = data
                self.assertIn("RECORD does not match", self.problems())

    def test_rejects_unknown_headers_and_another_description(self):
        for extra in (b"Author-email: a@example.invalid", b"Home-page: x"):
            with self.subTest(extra=extra):
                changed = METADATA.replace(b"Name:", extra + b"\nName:")
                self.wheel[f"{INFO}/METADATA"] = changed
                self.sdist[f"{TOP}/PKG-INFO"] = changed
                found = self.problems()
                self.assertEqual(found.count("unexpected metadata headers"), 2)
        self.wheel[f"{INFO}/METADATA"] = METADATA + b"more\n"
        self.sdist[f"{TOP}/PKG-INFO"] = METADATA + b"more\n"
        self.assertEqual(self.problems().count("not the SDK README"), 2)

    def test_rejects_an_added_project_url(self):
        changed = METADATA.replace(b"Name:", b"Project-URL: x, y\nName:")
        self.wheel[f"{INFO}/METADATA"] = changed
        self.sdist[f"{TOP}/PKG-INFO"] = changed
        self.assertEqual(self.problems().count("expected Project-URL"), 2)

    def test_rejects_wheel_links_tags_and_entry_points(self):
        link = zipfile.ZipInfo("noinxtrace/link.py")
        link.external_attr = 0o120777 << 16
        self.write()
        wheel = next(self.dist.glob("*.whl"))
        with zipfile.ZipFile(wheel, "a") as archive:
            archive.writestr(link, "/etc/passwd")
        found = "\n".join(checker.check(self.dist, self.root))
        self.assertIn("special file", found)

        self.wheel[f"{INFO}/WHEEL"] = WHEEL.replace(b"py3-none-any", b"cp313-cp313-any")
        self.assertIn("pure Python wheel", self.problems())
        self.wheel[f"{INFO}/WHEEL"] = WHEEL

        self.wheel[f"{INFO}/entry_points.txt"] = b""
        self.assertEqual(self.problems(), "")
        self.wheel[f"{INFO}/entry_points.txt"] = b"[console_scripts]\nx = y:z\n"
        self.assertIn("unexpected file", self.problems())

    def test_rejects_duplicate_members(self):
        found = self.problems(duplicate="noinxtrace/__init__.py")
        self.assertEqual(found.count("duplicate member"), 2)

    def test_rejects_unexpected_directories_and_directory_data(self):
        self.wheel["noinxtrace/extra/"] = b""
        found = self.problems(directories=[f"{TOP}/tests"])
        self.assertEqual(found.count("unexpected directory"), 2)
        del self.wheel["noinxtrace/extra/"]
        self.wheel["noinxtrace/"] = b"hidden"
        self.assertIn("directory entry with data", self.problems())

    def test_rejects_owner_names_trailing_data_and_gzip_names(self):
        self.assertIn("owner or pax header", self.problems(owner="someone"))
        self.assertIn("data after the end", self.problems(tail=b"hidden"))
        self.write()
        sdist = self.dist / f"{TOP}.tar.gz"
        data = gzip.decompress(sdist.read_bytes())
        with (
            sdist.open("wb") as file,
            gzip.GzipFile(filename="secret", mode="wb", fileobj=file) as packed,
        ):
            packed.write(data)
        found = "\n".join(checker.check(self.dist, self.root))
        self.assertIn("gzip header", found)

    def test_rejects_a_symlink_in_the_source(self):
        # Reported by name, so the test also runs where links need privileges.
        def linked(path):
            return path.name == "__init__.py"

        with mock.patch.object(Path, "is_symlink", autospec=True, side_effect=linked):
            self.assertIn("symlink in the source", self.problems())

    def test_rejects_another_gitignore(self):
        (self.dist / ".gitignore").write_bytes(b"!*")
        self.assertIn("unexpected entry", self.problems())

    def test_rejects_extra_distributions(self):
        (self.dist / "noinxtrace-9.9.9.tar.gz").write_bytes(b"")
        self.assertIn("unexpected entry", self.problems())

    def test_release_tag_must_match_a_final_version_with_a_changelog(self):
        self.assertIn("does not match", self.problems(tag="v1.2.4"))
        self.assertIn("does not match", self.problems(tag=VERSION))
        (self.root / "CHANGELOG.md").write_text("## [Unreleased]\n", encoding="utf-8")
        self.assertIn("no section", self.problems(tag=f"v{VERSION}"))
        for version in ("0.0.0", "1.2.3rc1"):
            problems = []
            checker.check_release(f"v{version}", version, self.root, problems)
            self.assertIn("not a releasable", problems[0])

    def test_writes_one_digest_per_distribution(self):
        self.write()
        lines = checker.digests(self.dist).splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(len(line.split("  ")[0]) == 64 for line in lines))


class RepositoryTests(unittest.TestCase):
    def test_sdk_license_is_the_repository_license(self):
        self.assertEqual(
            (ROOT / "packages/sdk/LICENSE").read_bytes(),
            (ROOT / "LICENSE").read_bytes(),
        )

    @unittest.skipUnless(sys.version_info >= (3, 11), "tomllib needs 3.11")
    def test_expected_dependencies_match_the_project(self):
        import tomllib

        with (ROOT / "packages/sdk/pyproject.toml").open("rb") as file:
            project = tomllib.load(file)["project"]
        self.assertEqual(project["license-files"], ["LICENSE"])
        self.assertEqual(project["requires-python"], checker.REQUIRES_PYTHON)
        self.assertEqual(project["dependencies"], [])
        declared = set()
        for extra, values in project["optional-dependencies"].items():
            for value in values:
                spec, _, python = checker.requirement(value)
                declared.add((spec, extra, python))
        self.assertEqual(declared, checker.REQUIRES)


if __name__ == "__main__":
    unittest.main()
