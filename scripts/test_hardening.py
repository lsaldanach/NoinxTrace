"""Offline checks that docs/HARDENING.md still matches the shipped stack.

Stdlib only. CI discovers these tests with ``python -B -m unittest discover -s scripts``.
The guide names settings, routes, services, commands and limits. Each one must
exist in the code or the Compose file, and the guide must use only placeholder
names and carry no credential-like text. A failure means the guide or the code
changed without the other.
"""

import ast
import importlib.util
import ipaddress
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
GUIDE = DOCS / "HARDENING.md"
SERVER_APP = ROOT / "apps" / "server" / "app"

LABEL = re.compile(r"\*\*(Verified|Proposed|Gap)\b")
FENCE = re.compile(r"^```")
HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*$")

# Documentation-reserved or loopback names only.
ALLOWED_HOSTS = {
    "example.invalid",
    "localhost",
    # The repository owner appears in the public README and SECURITY links.
    "github.com",
}
ALLOWED_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in (
        "127.0.0.1",
        "0.0.0.0",
        "192.0.2.0/24",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "::1",
        "2001:db8::/32",
        "3fff::/20",
    )
)
ENV_NAME = re.compile(r"\bNOINXTRACE_[A-Z][A-Z0-9_]*\b")


def read(path):
    return path.read_text(encoding="utf-8")


def guide_text():
    return read(GUIDE)


def split_blocks(text):
    """Return (prose_lines, code_blocks). A block is (start_line, lang, body)."""
    prose, blocks, current, start, lang = [], [], None, 0, ""
    for number, line in enumerate(text.splitlines(), 1):
        if FENCE.match(line):
            if current is None:
                current, start, lang = [], number, line[3:].strip()
            else:
                blocks.append((start, lang, "\n".join(current)))
                current = None
            continue
        if current is None:
            prose.append((number, line))
        else:
            current.append(line)
    if current is not None:
        raise AssertionError(f"unterminated code fence at line {start}")
    return prose, blocks


def sections(text):
    """Map each line number to the heading chain; return a list of sections.

    A section is (level, title, first_line, lines) where lines are (number, text)
    including fenced content, up to the next heading of any level.
    """
    result, current, in_fence = [], None, False
    for number, line in enumerate(text.splitlines(), 1):
        if FENCE.match(line):
            in_fence = not in_fence
        match = None if in_fence else HEADING.match(line)
        if match:
            current = (len(match.group(1)), match.group(2), number, [])
            result.append(current)
        elif current is not None:
            current[3].append((number, line))
    return result


def slug(title):
    """GitHub-style anchor for a heading title."""
    title = re.sub(r"`([^`]*)`", r"\1", title)
    title = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", title)
    title = title.lower().strip()
    title = re.sub(r"[^\w\- ]", "", title)
    return title.replace(" ", "-")


def anchors(path):
    seen, result, in_fence = {}, set(), False
    for line in read(path).splitlines():
        if FENCE.match(line):
            in_fence = not in_fence
        match = None if in_fence else HEADING.match(line)
        if not match:
            continue
        base = slug(match.group(2))
        count = seen.get(base, 0)
        seen[base] = count + 1
        result.add(base if count == 0 else f"{base}-{count}")
    return result


def links(path):
    """Yield (line, target) for inline Markdown links outside code fences."""
    in_fence = False
    for number, line in enumerate(read(path).splitlines(), 1):
        if FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        stripped = re.sub(r"`[^`]*`", "", line)
        for match in re.finditer(r"\[[^\]]*\]\(([^)\s]+)\)", stripped):
            yield number, match.group(1)


def check_links(testcase, path):
    problems = []
    for number, target in links(path):
        if re.match(r"^[a-z][a-z0-9+.-]*:", target):
            continue
        name, _, fragment = target.partition("#")
        destination = path if not name else (path.parent / unquote(name)).resolve()
        if not destination.exists():
            problems.append(f"{path.name}:{number} missing file {target}")
            continue
        if (
            fragment
            and destination.suffix == ".md"
            and fragment not in anchors(destination)
        ):
            problems.append(f"{path.name}:{number} missing anchor {target}")
    testcase.assertEqual(problems, [])


def source_corpus():
    """Source files and shipped configuration that define environment settings."""
    paths = [
        ROOT / "docker-compose.yml",
        ROOT / "Makefile",
        ROOT / "scripts" / "compose_secrets.py",
        ROOT / "apps" / "web" / "next.config.ts",
        SERVER_APP.parent / "Dockerfile",
        *SERVER_APP.parent.glob("container-*"),
        *(ROOT / "compose").glob("*.sh"),
        *SERVER_APP.rglob("*.py"),
    ]
    return "\n".join(read(path) for path in paths)


def load_settings_module():
    spec = importlib.util.spec_from_file_location(
        "hardening_settings", SERVER_APP / "core" / "settings.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def route_paths():
    """Full route paths from APIRouter prefixes plus decorator paths."""
    paths = set()
    for file in (SERVER_APP / "api").rglob("*.py"):
        text = read(file)
        prefix = re.search(r'APIRouter\([^)]*prefix="([^"]*)"', text)
        base = prefix.group(1) if prefix else ""
        for match in re.finditer(
            r'@router\.(?:get|post|put|delete|patch|api_route)\("([^"]*)"', text
        ):
            paths.add(base + match.group(1))
    return paths


def normalize_route(path):
    return re.sub(r"\{[^}]+\}", "{}", path)


def cli_options():
    """Read argparse registrations without importing the application."""
    tree = ast.parse(read(SERVER_APP / "cli.py"))
    parser = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_parser"
    )
    options, owners = {}, {}
    for statement in parser.body:
        call = getattr(statement, "value", None)
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
            continue
        receiver = call.func.value
        if call.func.attr == "add_parser" and isinstance(statement, ast.Assign):
            command = ast.literal_eval(call.args[0])
            owners[statement.targets[0].id] = command
            options[command] = set()
        elif isinstance(receiver, ast.Name) and receiver.id in owners:
            command = owners[receiver.id]
            if call.func.attr == "add_mutually_exclusive_group":
                owners[statement.targets[0].id] = command
            elif call.func.attr == "add_argument":
                options[command].update(
                    arg.value for arg in call.args if isinstance(arg, ast.Constant)
                )
    return options


class GuideStructureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = guide_text()
        cls.prose, cls.blocks = split_blocks(cls.text)
        cls.sections = sections(cls.text)

    def test_every_code_block_follows_a_label_in_its_section(self):
        problems = []
        for start, lang, _ in self.blocks:
            owner = None
            for section in self.sections:
                if section[2] < start:
                    owner = section
            self.assertIsNotNone(owner, f"block at line {start} has no heading")
            if re.match(r"^V\d\d ", owner[1]):
                continue  # a check carries its label in its Status line
            before = "\n".join(text for number, text in owner[3] if number < start)
            if not LABEL.search(before):
                problems.append(f"line {start} ({owner[1]})")
        self.assertEqual(problems, [], "code blocks outside a labelled section")

    def test_every_check_has_command_expectation_failure_and_status(self):
        checks = [s for s in self.sections if re.match(r"^V\d\d ", s[1])]
        numbers = [int(s[1][1:3]) for s in checks]
        self.assertEqual(numbers, list(range(1, len(checks) + 1)), "gap in V numbers")
        self.assertGreaterEqual(len(checks), 20)
        for _, title, _, lines in checks:
            body = "\n".join(text for _, text in lines)
            self.assertIn("```", body, f"{title}: no command")
            self.assertRegex(body, r"\*\*Expect\*\*", title)
            self.assertRegex(body, r"\*\*Failure means\*\*", title)
            self.assertRegex(
                body, r"\*\*Status\*\*:.*\*\*(Verified|Proposed|Gap)", title
            )

    def test_checks_referenced_by_number_exist(self):
        defined = {
            m.group(1) for m in re.finditer(r"^#### (V\d\d) ", self.text, re.MULTILINE)
        }
        used = set(re.findall(r"\bV\d\d\b", self.text))
        self.assertEqual(used - defined, set())
        for token in re.findall(r"\bV(\d\d) to V(\d\d)\b", self.text):
            low, high = (int(token[0]), int(token[1]))
            self.assertLessEqual(high, len(defined))
            self.assertLess(low, high)

    def test_required_topics_are_present(self):
        titles = " | ".join(s[1].lower() for s in self.sections)
        for topic in (
            "reverse proxy",
            "payload-free logs",
            "ingest key rotation",
            "ingest pepper",
            "backups",
            "restore into isolation",
            "upgrade and rollback",
            "rollback decision point",
            "synthetic verification checklist",
            "known gaps",
        ):
            self.assertIn(topic, titles)
        text = self.text.lower()
        for phrase in (
            "never public",
            "off-host custody",
            "forwarded-header",
            "host validation",
            "loopback",
            "firewall",
        ):
            self.assertIn(phrase, text)


class GuideMatchesCodeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = guide_text()
        cls.prose, cls.blocks = split_blocks(cls.text)
        cls.corpus = source_corpus()
        cls.compose = json.loads(read(ROOT / "docker-compose.yml"))
        cls.makefile = read(ROOT / "Makefile")

    def test_environment_variables_exist_in_code_or_compose(self):
        names = set(ENV_NAME.findall(self.text))
        self.assertGreater(len(names), 8)
        self.assertEqual(names - set(ENV_NAME.findall(self.corpus)), set())

    def test_file_backed_variables_are_really_file_backed(self):
        settings_text = read(SERVER_APP / "core" / "settings.py") + read(
            SERVER_APP / "core" / "ingest_keys.py"
        )
        self.assertIn("NOINXTRACE_INGEST_KEY_PEPPER", settings_text)
        self.assertIn("_FILE", settings_text)
        self.assertIn(
            "NOINXTRACE_DB_PASSWORD_FILE",
            read(ROOT / "apps" / "server" / "container-entrypoint.sh"),
        )
        # The provider key also has a file form, and only the overlay sets it.
        gateway = read(SERVER_APP / "provider_gateway.py")
        self.assertIn("NOINXTRACE_REPLAY_OPENAI_API_KEY", gateway)
        name = "NOINXTRACE_REPLAY_OPENAI_API_KEY_FILE"
        self.assertIn(name, gateway)
        self.assertIn(name, read(ROOT / "docker-compose.provider.yml"))
        self.assertNotIn(name, read(ROOT / "docker-compose.yml"))

    def test_compose_services_and_commands(self):
        services = set(self.compose["services"])
        self.assertEqual(services, {"db", "migrate", "api", "dashboard"})
        shell = "\n".join(
            body for _, lang, body in self.blocks if lang in {"sh", "bash"}
        )
        shell = shell.replace("\\\n", " ")
        compose = re.findall(r"\bdocker compose\b[^\n]+", shell)
        self.assertEqual(len(compose), 1, "use nt_compose for every Compose command")
        self.assertEqual(
            re.findall(r" -f (\S+)", compose[0]),
            ["docker-compose.yml", "compose.remote.yml", "compose.pepper.yml"],
        )
        commands = re.findall(
            r"\bnt_compose (\w+)(?: +-[\w-]+(?:=\w+)?)*([^\n|&;]*)", shell
        )
        self.assertGreater(len(commands), 5)
        for command, arguments in commands:
            words = arguments.split()
            if command in {"exec", "run"}:
                self.assertIn(words[0], services)
            elif command in {"up", "stop", "ps", "logs"}:
                self.assertLessEqual(set(words), services)

    def test_published_ports_and_networks_match_the_guide(self):
        ports = {
            name: service.get("ports", [])
            for name, service in self.compose["services"].items()
        }
        self.assertEqual(ports["api"], ["127.0.0.1:8000:8000"])
        self.assertEqual(ports["dashboard"], ["127.0.0.1:3000:3000"])
        self.assertEqual(ports["db"], [])
        self.assertEqual(ports["migrate"], [])
        self.assertTrue(self.compose["networks"]["database"]["internal"])
        self.assertFalse(self.compose["networks"]["web"].get("internal", False))
        for needle in ("127.0.0.1:8000", "127.0.0.1:3000"):
            self.assertIn(needle, self.text)

    def test_hardening_flags_stated_in_the_guide_are_in_compose(self):
        for name in ("api", "dashboard", "db", "migrate"):
            service = self.compose["services"][name]
            self.assertEqual(service.get("cap_drop"), ["ALL"], name)
            self.assertIn(
                "no-new-privileges:true", service.get("security_opt", []), name
            )
        api = self.compose["services"]["api"]
        env = api["environment"]
        self.assertEqual(env["NOINXTRACE_ALLOWED_ORIGINS"], "http://127.0.0.1:3000")
        self.assertEqual(env["NOINXTRACE_ALLOWED_HOSTS"], "127.0.0.1,api")
        self.assertEqual(env["NOINXTRACE_COOKIE_SECURE"], "false")
        self.assertNotIn("NOINXTRACE_METRICS_PORT", env)
        self.assertFalse(
            [k for k in env if "REPLAY" in k], "Compose must not pass replay settings"
        )
        for key in env:
            if re.search(r"PASSWORD|PEPPER", key):
                self.assertTrue(key.endswith("_FILE"), key)
        # The server command comes from the image, so Compose must not override it.
        self.assertNotIn("command", api)
        self.assertNotIn("entrypoint", api)

    def test_dockerfile_command_matches_the_guide(self):
        dockerfile = read(ROOT / "apps" / "server" / "Dockerfile")
        cmd = re.search(r"^CMD (.*)$", dockerfile, re.MULTILINE).group(1)
        self.assertIn('"--no-proxy-headers"', cmd)
        self.assertIn('"--no-access-log"', cmd)
        self.assertIn('"0.0.0.0"', cmd)
        self.assertIn('"8000"', cmd)

    def test_make_targets_named_in_the_guide_exist(self):
        targets = set(re.findall(r"^([a-z-]+):", self.makefile, re.MULTILINE))
        for target in set(re.findall(r"(?m)(?:^|`)make ([a-z-]+)", self.text)):
            self.assertIn(target, targets)

    def test_cli_commands_and_flags_exist(self):
        options = cli_options()
        examples = re.findall(
            r"(?:app\.cli |`)([a-z][a-z-]*) ((?:--[^`\n]*)?)",
            self.text.replace("\\\n", " "),
        )
        for command in re.findall(r"app\.cli ([a-z-]+)", self.text):
            self.assertIn(command, options)
        checked = set()
        for command, arguments in examples:
            if command in options:
                flags = set(re.findall(r"(?<![\w-])--[a-z][\w-]*", arguments))
                self.assertLessEqual(flags, options[command], command)
                checked.update((command, flag) for flag in flags)
        self.assertTrue(
            {("set-password", "--username"), ("set-search", "--disable")} <= checked
        )

    def test_routes_named_in_the_guide_exist(self):
        existing = {normalize_route(p) for p in route_paths()}
        guide = re.sub(r"\$(?:API|PUBLIC)\b", "", self.text)
        guide = re.sub(
            r"\$PROJECT\b|00000000-0000-4000-8000-000000000000",
            "{project_id}",
            guide,
        )
        guide = re.sub(r"\$OLD_ID\b", "{public_id}", guide)
        named = set(re.findall(r"(?<![\w.])(/(?:v1|otlp)/[A-Za-z0-9_{}/.-]*)", guide))
        named |= {"/healthz", "/readyz"}
        self.assertGreater(len(named), 8)
        missing = []
        for path in sorted(named):
            path = path.rstrip("/.")
            if normalize_route(path) in existing:
                continue
            # These prose references name route families, not concrete endpoints.
            if path in {"/v1/datasets", "/v1/replay"} and any(
                e.startswith(path + "/") for e in existing
            ):
                continue
            missing.append(path)
        self.assertEqual(missing, [])
        keys = "/v1/projects/{project_id}/ingest-keys"
        for path in (keys, keys + "/{public_id}/rotate", keys + "/{public_id}/revoke"):
            self.assertIn(path, named)
        code = read(SERVER_APP / "api" / "v1" / "ingest_keys.py")
        handlers = set(re.findall(r'@router\.(\w+)\("([^"]*)"', code))
        commands = re.findall(
            r'(?m)^\s*curl\b([^\n]+)"' + re.escape(keys) + r'([^"\n]*)"',
            guide.replace("\\\n", " "),
        )
        for args, suffix in commands:
            method = re.search(r"-X ([A-Z]+)\b", args)
            self.assertIn((method[1].lower() if method else "get", suffix), handlers)
        # The dashboard rewrites exactly the routes the guide lists.
        config = read(ROOT / "apps" / "web" / "next.config.ts")
        for source in (
            "/v1/session",
            "/v1/traces",
            "/v1/traces/search",
            "/v1/traces/:traceId",
            "/v1/metrics",
            "/v1/replay/preview",
            "/v1/replay",
            "/v1/replay/:replayId",
            "/v1/eval-runs",
        ):
            self.assertIn(f'"{source}"', config)
        for prefix in (
            "/v1/datasets/:datasetId(${uuid})/revisions/:revisionId(${uuid})",
            "/v1/eval-runs/:runId(${uuid})",
        ):
            self.assertIn(f"`{prefix}`", config)
        # A new rewrite fails here until the guide describes it.
        self.assertEqual(len(re.findall(r'"/v1/|`/v1/', config)), 11)
        # The run list shares its path with submission, which stays private.
        proxy = read(ROOT / "apps" / "web" / "src" / "proxy.ts")
        self.assertIn('"/v1/eval-runs"', proxy)
        self.assertNotIn("/v1/ingest", config)
        self.assertNotIn("/otlp", config)

    def test_limits_and_defaults_match_the_code(self):
        ingest = read(SERVER_APP / "ingest" / "decode.py")
        self.assertIn("MAX_BODY_BYTES = 1_048_576", ingest)
        self.assertIn("1,048,576", self.text)
        self.assertIn("MAX_BODY_BYTES = 8192", read(SERVER_APP / "api" / "http.py"))
        self.assertIn("8,192", self.text)
        self.assertIn(
            "max_bytes=27_000", read(SERVER_APP / "api" / "v1" / "playground.py")
        )
        self.assertIn("27,000", self.text)
        keys = read(SERVER_APP / "core" / "ingest_keys.py")
        self.assertIn("DEFAULT_ROTATION_OVERLAP = timedelta(days=1)", keys)
        self.assertIn("MAX_ROTATION_OVERLAP = timedelta(days=30)", keys)
        self.assertIn("DEFAULT_LAST_USED_INTERVAL = timedelta(minutes=5)", keys)
        self.assertIn(
            "overlap_seconds: int | None = Field(default=None, ge=0, le=30 * 86400)",
            read(SERVER_APP / "api" / "v1" / "ingest_keys.py"),
        )
        self.assertIn("1m", self.text)

    def test_session_and_login_defaults_match_the_code(self):
        settings = load_settings_module()
        auth = settings.AuthSettings(
            allowed_origins=frozenset({"https://trace.example.invalid"})
        )
        self.assertEqual(auth.cookie_secure, True)
        self.assertIn(f"Max-Age={auth.session_absolute_seconds}", self.text)
        self.assertIn(
            f"address budget defaults to {auth.login_max_failures_per_address} attempts "
            f"in {auth.login_window_seconds} seconds",
            self.text,
        )
        self.assertIn(
            f"per-account budget defaults to {auth.login_max_failures} attempts",
            self.text,
        )

    def test_cookie_names_match_the_code(self):
        sessions = read(SERVER_APP / "api" / "v1" / "sessions.py") + read(
            SERVER_APP / "core" / "settings.py"
        )
        self.assertIn("__Host-noinxtrace_session", sessions)
        self.assertIn("noinxtrace_session", sessions)
        self.assertIn("x-csrf-token", read(SERVER_APP / "api" / "v1" / "deps.py"))

    def test_metric_names_in_the_guide_exist(self):
        metrics = read(SERVER_APP / "core" / "metrics.py")
        names = re.findall(r"noinxtrace_(?:ingest|request|db)_[a-z_]+", self.text)
        self.assertGreaterEqual(len(names), 3)
        for name in names:
            base = re.sub(r"_(count|sum|bucket)$", "", name)
            self.assertIn(base, metrics, name)
        self.assertNotRegex(
            metrics, r"noinxtrace_jobs?_", "job series now exist: update the gap"
        )

    def test_job_gap_matches_the_code(self):
        # The guide says job state is read by SQL because there is no job metric.
        metrics = read(SERVER_APP / "core" / "metrics.py").lower()
        self.assertNotIn("job", metrics)
        self.assertNotIn("uncertain", metrics)
        self.assertIn("no job-queue series", self.text)
        self.assertIn("uncertain", self.text)

    def test_database_roles_and_secret_files_match(self):
        from compose_secrets import SECRET_NAMES

        for name in SECRET_NAMES:
            self.assertIn(name, self.text)
        for role in ("noinxtrace_owner", "noinxtrace_runtime"):
            self.assertIn(role, read(ROOT / "compose" / "00-roles.sh"))
            self.assertIn(role, self.text)
        self.assertIn("/.compose-secrets/", read(ROOT / ".gitignore"))

    def test_replay_and_metrics_listener_facts(self):
        settings = read(SERVER_APP / "core" / "settings.py")
        self.assertIn("NOINXTRACE_METRICS_PORT", settings)
        gateway = read(SERVER_APP / "provider_gateway.py")
        self.assertIn("NOINXTRACE_REPLAY_OPENAI_MODELS", gateway)
        self.assertIn("--no-access-log", read(ROOT / "apps" / "server" / "Dockerfile"))


class GuideHygieneTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = guide_text()

    def test_only_documentation_names_and_addresses(self):
        for match in re.finditer(r"https?://([A-Za-z0-9.-]+)", self.text):
            host = match.group(1).lower()
            if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", host):
                continue
            self.assertTrue(
                host in ("api", "127.0.0.1")
                or host in ALLOWED_HOSTS
                or host.endswith(".invalid"),
                host,
            )
        for token in re.findall(r"\b[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+\b", self.text):
            lowered = token.lower().rstrip(".")
            if re.fullmatch(r"\d+(?:\.\d+)+", lowered):
                continue
            if lowered.endswith(
                (
                    ".md",
                    ".py",
                    ".yml",
                    ".yaml",
                    ".ts",
                    ".sh",
                    ".pem",
                    ".dump",
                    ".age",
                    ".sha256",
                    ".manifest",
                    ".log",
                    ".conf",
                    ".json",
                    ".maintenance",
                    ".env",
                    ".sql",
                    ".local",
                )
            ):
                continue
            tld = lowered.rsplit(".", 1)[-1]
            if tld in {"invalid"} or lowered in ALLOWED_HOSTS:
                continue
            # Dotted code identifiers (nginx directives, python attributes) have no
            # recognised public suffix here.
            self.assertNotIn(
                tld,
                {
                    "com",
                    "net",
                    "org",
                    "io",
                    "dev",
                    "app",
                    "cloud",
                    "pe",
                    "co",
                    "ai",
                    "xyz",
                },
                lowered,
            )
        ipv4 = re.findall(r"\b(?:\d{1,3}\.){3}\d{1,3}(?:/\d+)?\b", self.text)
        ipv6 = re.findall(
            r"(?<![\w:.])[a-f\d:.]*:[a-f\d:.]*:[a-f\d:.]*(?:%[\w.-]+)?(?:/\d+)?(?![\w:])",
            self.text,
            re.IGNORECASE,
        )
        for address in ipv4 + ipv6:
            # Colons elsewhere in the guide can resemble an IPv6 address.
            candidate = address.rstrip(".")
            try:
                network = ipaddress.ip_network(candidate, strict=False)
            except ValueError:
                self.assertNotIn(address, ipv4, "invalid IPv4 address")
                continue
            allowed = any(
                network.version == reserved.version and network.subnet_of(reserved)
                for reserved in ALLOWED_NETWORKS
            )
            self.assertTrue(allowed, "use a documentation or loopback address")

    def test_no_credential_like_text(self):
        patterns = {
            "hex": r"\b[0-9a-fA-F]{32,}\b",
            "PEM": r"-----BEGIN [A-Z ]*(PRIVATE KEY|CERTIFICATE)-----",
            "provider key": r"\bsk-[A-Za-z0-9_-]{8,}",
            "ingest key": r"\bnxt_[0-9a-f]{8,}",
            "AWS key": r"\bAKIA[0-9A-Z]{12,}\b",
            "age identity": r"\bAGE-SECRET-KEY-",
            "long base64": r"(?<![$\w+/-])[A-Za-z0-9+/_-]{48,}={0,2}(?![\w+/-])",
            "assignment": r"(?i)(api[_-]?key|token|secret|password)\s*[:=]\s*['\"]?[A-Za-z0-9+/_-]{16,}",
        }
        for kind, pattern in patterns.items():
            self.assertFalse(
                bool(re.search(pattern, self.text)), f"credential-like text: {kind}"
            )

    def test_no_account_or_overclaim_language(self):
        lowered = self.text.lower()
        for phrase in (
            "high availability",
            "guarantees uptime",
            "zero downtime",
            "99.",
        ):
            self.assertNotIn(phrase, lowered)
        self.assertIn("no claim about availability, capacity or recovery time", lowered)

    def test_nginx_example_is_consistent(self):
        blocks = [b for b in split_blocks(self.text)[1] if b[1] == "nginx"]
        self.assertEqual(len(blocks), 1)
        config = blocks[0][2]
        self.assertEqual(config.count("{"), config.count("}"))
        directives = re.sub(r"(?m)^\s*#.*$", "", config)
        definitions = re.findall(
            r"\blog_format\s+(\w+)\s+((?:'[^']*'|\"[^\"]*\"|[^;'\"])*);",
            directives,
        )
        formats = dict(definitions)
        self.assertEqual(len(formats), len(definitions), "duplicate log format")
        allowed = {
            "time_iso8601",
            "remote_addr",
            "request_method",
            "uri",
            "status",
            "body_bytes_sent",
            "request_time",
        }
        for name, body in definitions:
            variables = set(re.findall(r"\$(?:\{)?([\w]+)", body))
            self.assertLessEqual(variables, allowed, name)
        self.assertIn("$uri", formats["noinxtrace_minimal"])
        for body in re.findall(r"\baccess_log\s+([^;]+);", directives):
            fields = body.split()
            if fields != ["off"]:
                self.assertGreaterEqual(len(fields), 2, "implicit combined format")
                self.assertIn(fields[1], formats)
        error_logs = re.findall(r"\berror_log\s+([^;]+);", directives)
        self.assertEqual(len(error_logs), 2)
        for body in error_logs:
            self.assertEqual(body.split()[1:], ["crit"])
        self.assertIn("proxy_set_header X-Forwarded-For $remote_addr;", config)
        self.assertNotIn("$proxy_add_x_forwarded_for", config)
        self.assertIn("ssl_reject_handshake on;", config)
        self.assertNotRegex(config, r"\blisten\s+(?:\S+:)?80\b")
        self.assertRegex(config, r"ssl_protocols TLSv1\.2 TLSv1\.3;")
        self.assertIn("Strict-Transport-Security", config)
        upstreams = set(re.findall(r"proxy_pass\s+(\S+);", config))
        self.assertEqual(upstreams, {"http://127.0.0.1:8000", "http://127.0.0.1:3000"})
        ingest = re.search(
            r"location = /v1/ingest \{(.*?)\n    \}", config, re.DOTALL
        ).group(1)
        self.assertIn("client_max_body_size 1m;", ingest)
        self.assertIn("proxy_pass http://127.0.0.1:8000;", ingest)
        outside = config.replace(ingest, "")
        self.assertIn("client_max_body_size  32k;", outside)
        # Replay is forwarded by the dashboard, so it is limited there, not hidden.
        replay = re.search(
            r"location /v1/replay \{(.*?)\n    \}", config, re.DOTALL
        ).group(1)
        self.assertIn("limit_req zone=noinxtrace_replay ", replay)
        self.assertIn("proxy_pass http://127.0.0.1:3000;", replay)
        for ignored in (
            "metrics",
            "healthz",
            "readyz",
            "ingest-keys",
            "datasets",
        ):
            for line in config.splitlines():
                if line.strip().startswith("location"):
                    self.assertNotIn(ignored, line)
        # Every location that reaches the API port is ingest or OTLP.
        for match in re.finditer(
            r"#?\s*location ([^\{]*)\{(.*?)\n\s*#?\s*\}", config, re.DOTALL
        ):
            if "127.0.0.1:8000" in match.group(2):
                self.assertRegex(match.group(1), r"/v1/ingest|/otlp/v1/traces")

    def test_ingest_limit_in_nginx_equals_the_code_bound(self):
        ingest = read(SERVER_APP / "ingest" / "decode.py")
        bound = int(
            re.search(r"MAX_BODY_BYTES = ([\d_]+)", ingest).group(1).replace("_", "")
        )
        self.assertEqual(bound, 1024 * 1024)

    def test_compose_override_in_the_guide_is_valid_and_safe(self):
        blocks = [b for b in split_blocks(self.text)[1] if b[1] == "yaml"]
        self.assertGreaterEqual(len(blocks), 2)
        for _, _, body in blocks:
            self.assertNotIn("ports:", body)
            self.assertNotIn("privileged", body)
            self.assertNotIn("0.0.0.0", body)
        remote = blocks[0][2]
        self.assertIn(
            "NOINXTRACE_ALLOWED_ORIGINS: https://trace.example.invalid", remote
        )
        self.assertIn('NOINXTRACE_COOKIE_SECURE: "true"', remote)
        self.assertIn(
            "NOINXTRACE_ALLOWED_HOSTS: trace.example.invalid,api,127.0.0.1", remote
        )

    @unittest.skipUnless(shutil.which("docker"), "docker CLI is not installed")
    def test_override_files_parse_with_docker_compose_config(self):
        blocks = [b for b in split_blocks(self.text)[1] if b[1] == "yaml"]
        env = {
            "NOINXTRACE_UID": "1000",
            "NOINXTRACE_GID": "1000",
            "COMPOSE_PROJECT_NAME": "noinxtrace-hardening-check",
        }
        env = {**os.environ, **env}

        with tempfile.TemporaryDirectory() as tmp:
            overrides = []
            for index, (_, _, body) in enumerate(blocks):
                override = Path(tmp) / f"override{index}.yml"
                override.write_text(body, encoding="utf-8")
                overrides.extend(["-f", str(override)])
            try:
                result = subprocess.run(
                    [
                        "docker",
                        "compose",
                        "-f",
                        str(ROOT / "docker-compose.yml"),
                        *overrides,
                        "config",
                        "--quiet",
                    ],
                    cwd=ROOT,
                    env=env,
                    capture_output=True,
                    check=False,
                    text=True,
                    timeout=60,
                )
            except (OSError, subprocess.TimeoutExpired) as error:
                self.skipTest(f"docker compose not usable: {type(error).__name__}")
            if "is not a docker command" in result.stderr:
                self.skipTest("docker compose plugin is not installed")
            self.assertEqual(result.returncode, 0, result.stderr[:300])


class LinkTests(unittest.TestCase):
    def test_guide_links_and_anchors_resolve(self):
        check_links(self, GUIDE)

    def test_linked_docs_resolve_and_link_back(self):
        for name in ("OPERATIONS.md", "THREAT-MODEL.md"):
            path = DOCS / name
            check_links(self, path)
            self.assertIn("(HARDENING.md)", read(path), name)
        readme = SERVER_APP.parent / "README.md"
        self.assertTrue(
            any("docs/HARDENING.md#" in target for _, target in links(readme))
        )
        check_links(self, readme)

    def test_link_placement_in_threat_model_and_operations(self):
        # THREAT-MODEL links the guide from the data path section only.
        text = read(DOCS / "THREAT-MODEL.md")
        data_path = text.split("## Data path", 1)[1].split("\n## ", 1)[0]
        self.assertIn("HARDENING.md", data_path)
        self.assertEqual(text.count("HARDENING.md"), 1)
        operations = read(DOCS / "OPERATIONS.md")
        lifecycle = operations.split("## Lifecycle and recovery", 1)[1].split(
            "\n## ", 1
        )[0]
        self.assertIn("HARDENING.md", lifecycle)


if __name__ == "__main__":
    unittest.main()
