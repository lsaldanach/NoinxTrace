"""One bounded text completion at a server-owned destination."""

import asyncio
import ipaddress
import json
import os
import re
import socket
import ssl
import stat
from dataclasses import dataclass, field
from http.client import HTTPException, parse_headers
from io import BytesIO
from typing import Protocol

from app.ingest.decode import decode
from app.ingest.errors import IngestError

OPENAI_PROVIDER = "openai"
OPENAI_HOST = "api.openai.com"
OPENAI_PATH = "/v1/chat/completions"
MAX_RESPONSE_BYTES = 65_536
MAX_HEADER_BYTES = 16_384
TIMEOUT_SECONDS = 10
MODEL_ID = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}"
_API_KEY_ENV = "NOINXTRACE_REPLAY_OPENAI_API_KEY"
_API_KEY_FILE_ENV = "NOINXTRACE_REPLAY_OPENAI_API_KEY_FILE"
_API_KEY_PATTERN = r"[!-~]{16,512}"


class GatewayError(Exception):
    """An upstream failure with no provider-supplied details."""


class RequestNotCharged(GatewayError):
    """Nothing was written to the provider, or it refused the request."""


@dataclass(frozen=True, slots=True)
class Route:
    provider: str
    model: str
    destination: str


@dataclass(frozen=True, slots=True)
class Completion:
    text: str = field(repr=False)
    input_tokens: int
    output_tokens: int


class Gateway(Protocol):
    def route(self, provider: str, model: str) -> Route | None: ...

    def contains_credential(self, text: str) -> bool: ...

    async def complete(
        self,
        route: Route,
        prompt: str,
        max_output_tokens: int,
        *,
        deadline: float,
        instructions: str | None = None,
    ) -> Completion: ...


# IPv6 prefixes that embed or tunnel an IPv4 address. An attacker-controlled
# resolver could use them to reach an internal host through a translator.
_EMBEDDING_NETWORKS = tuple(
    ipaddress.ip_network(value)
    for value in ("2002::/16", "64:ff9b::/96", "64:ff9b:1::/48", "2001::/32")
)


def _public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    checked = getattr(ip, "ipv4_mapped", None) or ip
    return not (
        not checked.is_global
        or checked.is_multicast
        or checked.is_reserved
        or (
            checked.version == 6
            and any(checked in network for network in _EMBEDDING_NETWORKS)
        )
    )


async def _connect() -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    records = await asyncio.get_running_loop().getaddrinfo(
        OPENAI_HOST, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
    )
    addresses = []
    for family, _, _, _, address in records:
        try:
            ip = ipaddress.ip_address(address[0])
        except ValueError:
            raise RequestNotCharged("invalid destination") from None
        # One unacceptable record rejects the whole answer.
        if not _public(ip):
            raise RequestNotCharged("invalid destination")
        addresses.append((family, str(ip)))
    if not addresses:
        raise RequestNotCharged("destination unavailable")
    family, address = addresses[0]
    return await asyncio.open_connection(
        address,
        443,
        family=family,
        flags=socket.AI_NUMERICHOST,
        ssl=ssl.create_default_context(),
        server_hostname=OPENAI_HOST,
        limit=MAX_HEADER_BYTES,
    )


async def _response(reader: asyncio.StreamReader) -> bytes:
    line = await reader.readuntil(b"\r\n")
    status = line[:-2]
    # The status line alone settles a refusal, whatever follows it.
    if re.fullmatch(rb"HTTP/1\.[01] (?:401|403|404|429)(?: [^\r\n]*)?", status):
        raise RequestNotCharged("provider refused the request")
    if not re.fullmatch(rb"HTTP/1\.[01] 200(?: [^\r\n]*)?", status):
        # A redirect is a failure. The Location header is never interpreted.
        raise GatewayError("unexpected provider status")
    fields = bytearray()
    while not fields.endswith(b"\r\n\r\n") and fields != b"\r\n":
        fields += await reader.readuntil(b"\r\n")
        if len(line) + len(fields) > MAX_HEADER_BYTES:
            raise GatewayError("response headers too large")
    try:
        headers = parse_headers(BytesIO(fields))
    except (HTTPException, ValueError):
        raise GatewayError("invalid response headers") from None
    if headers.defects or headers.get_all("Transfer-Encoding"):
        raise GatewayError("unsupported response framing")
    encoding = headers.get_all("Content-Encoding", [])
    if encoding and encoding != ["identity"]:
        raise GatewayError("unsupported response encoding")
    lengths = headers.get_all("Content-Length", [])
    if lengths:
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,6}", lengths[0]):
            raise GatewayError("invalid response length")
        size = int(lengths[0])
        if size > MAX_RESPONSE_BYTES:
            raise GatewayError("response too large")
        return await reader.readexactly(size)
    body = bytearray()
    while chunk := await reader.read(min(8192, MAX_RESPONSE_BYTES + 1 - len(body))):
        body.extend(chunk)
        if len(body) > MAX_RESPONSE_BYTES:
            raise GatewayError("response too large")
    return bytes(body)


def _completion(body: bytes) -> Completion:
    try:
        value = decode(body)
        [choice] = value["choices"]
        message = choice["message"]
        text = message["content"]
        input_tokens = value["usage"]["prompt_tokens"]
        output_tokens = value["usage"]["completion_tokens"]
        if (
            message["role"] != "assistant"
            or choice["finish_reason"] not in {"stop", "length"}
            or message.get("tool_calls") is not None
            or message.get("function_call") is not None
            or not isinstance(text, str)
            or type(input_tokens) is not int
            or type(output_tokens) is not int
            or min(input_tokens, output_tokens) < 0
        ):
            raise ValueError
        # A lone surrogate cannot be stored or sent on; it is a malformed reply.
        text.encode("utf-8")
    except (IngestError, KeyError, TypeError, ValueError, UnicodeError):
        raise GatewayError("invalid provider response") from None
    return Completion(text, input_tokens, output_tokens)


class OpenAIGateway:
    def __init__(self, models: frozenset[str], credential: str = "") -> None:
        if (
            len(models) > 32
            or any(not re.fullmatch(MODEL_ID, model) for model in models)
            or (models and not re.fullmatch(_API_KEY_PATTERN, credential))
        ):
            raise ValueError("invalid replay provider configuration")
        self._models = models
        self._credential = credential

    def route(self, provider: str, model: str) -> Route | None:
        if provider == OPENAI_PROVIDER and model in self._models:
            return Route(provider, model, f"https://{OPENAI_HOST}{OPENAI_PATH}")
        return None

    def contains_credential(self, text: str) -> bool:
        return bool(self._credential and self._credential in text)

    async def complete(
        self,
        route: Route,
        prompt: str,
        max_output_tokens: int,
        *,
        deadline: float,
        instructions: str | None = None,
    ) -> Completion:
        """Send one text request. ``instructions`` is server-owned text only.

        Untrusted text belongs in ``prompt``, which is always the user message.
        No tools are offered and a reply that calls one is rejected.
        """
        if self.route(route.provider, route.model) != route:
            raise RequestNotCharged("route disabled")
        if self.contains_credential(prompt) or self.contains_credential(
            instructions or ""
        ):
            raise RequestNotCharged("credential in prompt")
        messages = [{"role": "user", "content": prompt}]
        if instructions is not None:
            messages.insert(0, {"role": "system", "content": instructions})
        body = json.dumps(
            {
                "model": route.model,
                "messages": messages,
                "max_completion_tokens": max_output_tokens,
                "store": False,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        # A single direct TLS connection, HTTP/1.0 close framing, no proxy,
        # cookies, compression, redirects or implicit request retries.
        head = (
            f"POST {OPENAI_PATH} HTTP/1.0\r\n"
            f"Host: {OPENAI_HOST}\r\n"
            f"Authorization: Bearer {self._credential}\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Accept-Encoding: identity\r\nConnection: close\r\n\r\n"
        ).encode("ascii")
        written = False
        try:
            loop = asyncio.get_running_loop()
            now = loop.time()
            deadline = min(deadline, now + TIMEOUT_SECONDS)
            async with asyncio.timeout_at(deadline):
                # Connecting stops early, so a connect timeout is told apart
                # from the deadline shared with the caller.
                async with asyncio.timeout_at(now + (deadline - now) * 0.9):
                    reader, writer = await _connect()
                try:
                    if loop.time() >= deadline:
                        raise TimeoutError
                    written = True
                    writer.write(head + body)
                    await writer.drain()
                    result = _completion(await _response(reader))
                finally:
                    writer.transport.abort()
        except (OSError, EOFError, asyncio.LimitOverrunError):
            failure = GatewayError if written else RequestNotCharged
            raise failure("provider unavailable") from None
        if self.contains_credential(result.text):
            raise GatewayError("credential in response")
        return result


def _credential() -> str:
    path = os.getenv(_API_KEY_FILE_ENV)
    if path is None:
        return os.getenv(_API_KEY_ENV, "")
    if _API_KEY_ENV in os.environ:
        raise ValueError(f"Set only one of {_API_KEY_ENV} and {_API_KEY_FILE_ENV}")
    try:
        # A misconfigured FIFO must not block startup before the type check.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as source:
            mode = os.fstat(source.fileno()).st_mode
            if not stat.S_ISREG(mode) or (os.name == "posix" and mode & 0o077):
                raise ValueError(f"{_API_KEY_FILE_ENV} must be a private regular file")
            candidate = source.read(513).decode("ascii")
    except (OSError, UnicodeError):
        raise ValueError(f"{_API_KEY_FILE_ENV} cannot be loaded") from None
    if not re.fullmatch(_API_KEY_PATTERN, candidate):
        raise ValueError(f"{_API_KEY_FILE_ENV} must contain a valid provider key")
    return candidate


def load_gateway() -> Gateway:
    raw = os.getenv("NOINXTRACE_REPLAY_OPENAI_MODELS", "")
    models = (
        frozenset(value.strip() for value in raw.split(",")) if raw else frozenset()
    )
    return OpenAIGateway(models, _credential())
