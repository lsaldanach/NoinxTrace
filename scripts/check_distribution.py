"""Inspect a built noinxtrace wheel and sdist and record their SHA-256 digests.

Stdlib only, Python 3.11 or later. It reads archives in memory and never extracts or imports them.
Run it from a clean checkout of the revision that was built.
"""

import argparse
import base64
import csv
import gzip
import hashlib
import io
import re
import stat
import sys
import tarfile
import zipfile
from email.parser import BytesParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAME = "noinxtrace"
SUMMARY = "Python SDK for NoinxTrace"
REQUIRES_PYTHON = ">=3.10"
AUTHOR = "NoinxTrace maintainers"
KEYWORDS = "agents,llm,observability,telemetry,tracing"
CLASSIFIERS = [
    "Development Status :: 3 - Alpha",
    "Intended Audience :: Developers",
    "Programming Language :: Python :: 3",
    "Programming Language :: Python :: 3 :: Only",
    "Programming Language :: Python :: 3.10",
    "Programming Language :: Python :: 3.11",
    "Programming Language :: Python :: 3.12",
    "Programming Language :: Python :: 3.13",
    "Topic :: Software Development :: Libraries :: Python Modules",
    "Topic :: System :: Monitoring",
]
REPOSITORY = "https://github.com/lsaldanach/NoinxTrace"
PROJECT_URLS = [
    f"Homepage, {REPOSITORY}",
    f"Documentation, {REPOSITORY}/tree/main/docs",
    f"Source, {REPOSITORY}",
    f"Issues, {REPOSITORY}/issues",
    f"Changelog, {REPOSITORY}/blob/main/CHANGELOG.md",
]
# (requirement, extra, minimum Python). The base package has no dependencies.
# Change this together with packages/sdk/pyproject.toml.
REQUIRES = {
    ("langchain-core>=1.4.7", "langchain", "3.11"),
    ("langgraph>=1.2.14", "langchain", "3.11"),
    ("litellm>=1.108.3", "litellm", "3.11"),
}


def requirement(value):
    """Reduce a Requires-Dist value to the form of REQUIRES, or keep it as is."""
    spec, _, marker = value.partition(";")
    extra = python = ""
    for clause in marker.split(" and ") if marker.strip() else []:
        if match := re.fullmatch(r"""\s*extra\s*==\s*['"]([\w-]+)['"]\s*""", clause):
            extra = match[1]
        elif match := re.fullmatch(
            r"""\s*python(?:_full)?_version\s*>=\s*['"]([\d.]+)['"]\s*""", clause
        ):
            python = match[1]
        else:
            return (value, "", "")
    return (spec.replace(" ", ""), extra, python)


def unsafe(name):
    parts = name.rstrip("/").split("/")
    return "\\" in name or ":" in name or any(part in {"", ".", ".."} for part in parts)


def read_wheel(path, problems):
    """Return the files and the directory entries of a wheel."""
    members, directories = {}, set()
    with zipfile.ZipFile(path) as archive:
        for info in archive.infolist():
            name, mode = info.filename, info.external_attr >> 16
            if unsafe(name):
                problems.append(f"{path.name}: unsafe path {name!r}")
            elif stat.S_IFMT(mode) not in {0, stat.S_IFREG, stat.S_IFDIR}:
                problems.append(f"{path.name}: special file {name!r}")
            elif name in members or name.rstrip("/") in directories:
                problems.append(f"{path.name}: duplicate member {name!r}")
            elif not info.is_dir():
                members[name] = archive.read(info)
            elif info.file_size or archive.read(info):
                problems.append(f"{path.name}: directory entry with data {name!r}")
            else:
                directories.add(name.rstrip("/"))
    return members, directories


def read_sdist(path, problems):
    """Return the files and the directory entries of an sdist."""
    members, directories = {}, set()
    raw = path.read_bytes()
    # Byte 3 holds the gzip flags: an embedded file name, comment or extra field.
    if raw[3:4] != b"\0":
        problems.append(f"{path.name}: unexpected gzip header fields")
    data = gzip.decompress(raw)
    end = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        for info in archive.getmembers():
            blocks = (info.size + 511) // 512 if info.isreg() else 0
            end = info.offset_data + blocks * 512
            if (
                info.uname
                or info.gname
                or info.uid
                or info.gid
                or set(info.pax_headers) - {"path", "size"}
            ):
                problems.append(f"{path.name}: owner or pax header on {info.name!r}")
            if unsafe(info.name):
                problems.append(f"{path.name}: unsafe path {info.name!r}")
            elif info.name in members or info.name.rstrip("/") in directories:
                problems.append(f"{path.name}: duplicate member {info.name!r}")
            elif info.isdir() and not info.size:
                directories.add(info.name.rstrip("/"))
            elif not info.isreg():
                problems.append(f"{path.name}: special file {info.name!r}")
            else:
                members[info.name] = archive.extractfile(info).read()
        if archive.pax_headers:
            problems.append(f"{path.name}: global pax header")
    if data[end:].strip(b"\0"):
        problems.append(f"{path.name}: data after the end of the archive")
    return members, directories


def compare(label, archived, sources, generated, problems):
    """Require exactly the expected files, with source files unchanged."""
    members, directories = archived
    expected = sources.keys() | generated
    parents = {
        "/".join(parts[:depth])
        for parts in (name.split("/") for name in expected)
        for depth in range(1, len(parts))
    }
    for name in sorted(directories - parents):
        problems.append(f"{label}: unexpected directory {name!r}")
    for name in sorted(members.keys() - expected):
        problems.append(f"{label}: unexpected file {name!r}")
    for name in sorted(expected - members.keys()):
        problems.append(f"{label}: missing file {name!r}")
    for name in sorted(sources.keys() & members.keys()):
        if members[name] != sources[name]:
            problems.append(f"{label}: {name!r} differs from the source")


def check_record(label, members, record, problems):
    """RECORD must list every file of the wheel with its hash and size."""
    expected = []
    for name, data in members.items():
        if name == record:
            expected.append([name, "", ""])
            continue
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest())
        value = "sha256=" + digest.rstrip(b"=").decode()
        expected.append([name, value, str(len(data))])
    try:
        rows = list(csv.reader(io.StringIO(members.get(record, b"").decode())))
    except (UnicodeDecodeError, csv.Error):
        rows = []
    if sorted(rows) != sorted(expected):
        problems.append(f"{label}: RECORD does not match the files")


def check_project(label, data, source, problems):
    """uv rewrites pyproject.toml in the sdist. An install builds from that copy."""
    import tomllib

    try:
        same = tomllib.loads(data.decode()) == tomllib.loads(source.decode())
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        same = False
    if not same:
        problems.append(f"{label}: pyproject.toml does not match the project")


def check_metadata(label, data, version, readme, problems):
    """Only the known headers, with the SDK README as the description."""
    header, _, body = data.partition(b"\n\n")
    message = BytesParser().parsebytes(header)
    expected = {
        "Metadata-Version": ["2.4"],
        "Name": [NAME],
        "Version": [version],
        "Summary": [SUMMARY],
        "Keywords": [KEYWORDS],
        "Author": [AUTHOR],
        "Classifier": CLASSIFIERS,
        "Project-URL": PROJECT_URLS,
        "License-Expression": ["Apache-2.0"],
        "License-File": ["LICENSE"],
        "Requires-Python": [REQUIRES_PYTHON],
        "Description-Content-Type": ["text/markdown"],
    }
    for field, values in expected.items():
        if message.get_all(field, []) != values:
            problems.append(f"{label}: expected {field}: {values[0]}")
    listed = set(expected) | {"Requires-Dist", "Provides-Extra"}
    unknown = sorted(set(message.keys()) - listed)
    if unknown or message.defects or message.get_payload():
        problems.append(f"{label}: unexpected metadata headers {unknown}")
    if body != readme:
        problems.append(f"{label}: description is not the SDK README")
    requires = [requirement(value) for value in message.get_all("Requires-Dist", [])]
    if sorted(requires) != sorted(REQUIRES):
        problems.append(f"{label}: unexpected dependencies {sorted(requires)}")
    extras = sorted(message.get_all("Provides-Extra", []))
    if extras != sorted({extra for _, extra, _ in REQUIRES}):
        problems.append(f"{label}: unexpected extras {extras}")


def source_version(root):
    text = (root / "packages/sdk/pyproject.toml").read_text(encoding="utf-8")
    return re.search(r'(?m)^version = "([0-9A-Za-z.+]+)"', text)[1]


def check_release(tag, version, root, problems):
    if not re.fullmatch(r"\d+\.\d+\.\d+", version) or version == "0.0.0":
        problems.append(f"version {version} is not a releasable final version")
    if tag != f"v{version}":
        problems.append(f"tag {tag!r} does not match version {version}")
    changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    if not re.search(rf"(?m)^## \[{re.escape(version)}\]", changelog):
        problems.append(f"CHANGELOG.md has no section for {version}")


def check(dist, root=ROOT, tag=None):
    """Return a list of problems. An empty list means the files passed."""
    problems = []
    version = source_version(root)
    if tag is not None:
        check_release(tag, version, root, problems)

    wheel = dist / f"{NAME}-{version}-py3-none-any.whl"
    sdist = dist / f"{NAME}-{version}.tar.gz"
    for path in sorted(dist.iterdir()):
        # uv writes a .gitignore into its output directory.
        ignored = path.name == ".gitignore" and path.read_bytes().strip() == b"*"
        if path not in (wheel, sdist) and not ignored:
            problems.append(f"unexpected entry in the output directory: {path.name}")
    for path in (wheel, sdist):
        if not path.is_file() or path.is_symlink():
            problems.append(f"missing distribution: {path.name}")
            return problems

    sdk = root / "packages/sdk"
    inputs = [root / "LICENSE", sdk, sdk / "LICENSE", sdk / "README.md"]
    inputs += [sdk / "pyproject.toml", sdk / NAME, *(sdk / NAME).rglob("*")]
    for path in inputs:
        if path.is_symlink():
            problems.append(f"symlink in the source: {path.relative_to(root)}")
    license_text = (root / "LICENSE").read_bytes()
    package = {
        path.relative_to(sdk).as_posix(): path.read_bytes()
        for path in (sdk / NAME).rglob("*")
        if path.is_file() and (path.suffix == ".py" or path.name == "README.md")
    }

    readme = (sdk / "README.md").read_bytes()
    info = f"{NAME}-{version}.dist-info"
    members, directories = read_wheel(wheel, problems)
    check_record(wheel.name, members, f"{info}/RECORD", problems)
    listed = dict(members)
    # An empty entry points file declares nothing. Anything in it is unexpected.
    entry_points = f"{info}/entry_points.txt"
    if entry_points in listed and not listed[entry_points].strip():
        del listed[entry_points]
    compare(
        wheel.name,
        (listed, directories),
        package | {f"{info}/licenses/LICENSE": license_text},
        {f"{info}/{name}" for name in ("METADATA", "WHEEL", "RECORD")},
        problems,
    )
    metadata = members.get(f"{info}/METADATA", b"")
    check_metadata(wheel.name, metadata, version, readme, problems)
    tags = BytesParser().parsebytes(members.get(f"{info}/WHEEL", b""))
    if tags.get_all("Tag") != ["py3-none-any"] or tags["Root-Is-Purelib"] != "true":
        problems.append(f"{wheel.name}: expected a pure Python wheel")

    top = f"{NAME}-{version}"
    sources = {f"{top}/{name}": data for name, data in package.items()}
    project = (sdk / "pyproject.toml").read_bytes()
    sources[f"{top}/pyproject.toml.orig"] = project
    sources[f"{top}/README.md"] = readme
    sources[f"{top}/LICENSE"] = license_text
    archived = read_sdist(sdist, problems)
    generated = {f"{top}/PKG-INFO", f"{top}/pyproject.toml"}
    compare(sdist.name, archived, sources, generated, problems)
    files = archived[0]
    rewritten = files.get(f"{top}/pyproject.toml", b"")
    check_project(sdist.name, rewritten, project, problems)
    pkg_info = files.get(f"{top}/PKG-INFO", b"")
    check_metadata(sdist.name, pkg_info, version, readme, problems)

    # Nothing from the build machine: neither the checkout nor the home folder.
    local = {
        text.encode()
        for folder in (root, Path.home())
        if len(folder.parts) > 1
        for text in (str(folder), folder.as_posix())
    }
    for label, contents in ((wheel.name, members), (sdist.name, files)):
        for name, data in contents.items():
            if any(path in data for path in local):
                problems.append(f"{label}: {name!r} contains a local path")
    return problems


def digests(dist):
    return "".join(
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n"
        for path in sorted(dist.iterdir())
        if path.name.endswith((".whl", ".tar.gz"))
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dist", type=Path, help="directory written by uv build")
    parser.add_argument("--tag", help="release tag that must match the version")
    parser.add_argument("--digests", type=Path, help="write SHA256SUMS here")
    args = parser.parse_args(argv)
    try:
        problems = check(args.dist, tag=args.tag)
    except (OSError, tarfile.TarError, zipfile.BadZipFile) as error:
        problems = [f"unable to read the distributions: {error}"]
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        return 1
    sums = digests(args.dist)
    print(sums, end="")
    if args.digests:
        args.digests.write_bytes(sums.encode("ascii"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
