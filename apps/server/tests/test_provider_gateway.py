import asyncio
import json
import os
import socket
import ssl

import pytest

from app import provider_gateway
from app.provider_gateway import GatewayError, OpenAIGateway, RequestNotCharged, Route

KEY_ENV = "NOINXTRACE_REPLAY_OPENAI_API_KEY"
KEY_FILE_ENV = "NOINXTRACE_REPLAY_OPENAI_API_KEY_FILE"
MODELS_ENV = "NOINXTRACE_REPLAY_OPENAI_MODELS"


@pytest.fixture
def gateway_environment(monkeypatch):
    for name in (KEY_ENV, KEY_FILE_ENV, MODELS_ENV):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_gateway_defaults_to_no_routes_and_keeps_legacy_env(gateway_environment):
    assert provider_gateway.load_gateway().route("openai", "fixture-model") is None
    gateway_environment.setenv(MODELS_ENV, "fixture-model")
    with pytest.raises(ValueError, match="invalid replay provider configuration"):
        provider_gateway.load_gateway()
    gateway_environment.setenv(KEY_ENV, "LocalFixtureA0" * 2)
    assert provider_gateway.load_gateway().route("openai", "fixture-model") is not None


def test_file_backed_gateway_only_routes_listed_models(tmp_path, gateway_environment):
    key = tmp_path / "key"
    key.write_text("LocalFixtureA0" * 2, encoding="ascii")
    key.chmod(0o600)
    gateway_environment.setenv(KEY_FILE_ENV, str(key))
    gateway_environment.setenv(MODELS_ENV, " fixture-model, fixture-second ")
    gateway = provider_gateway.load_gateway()
    assert gateway.route("openai", "fixture-model") is not None
    assert gateway.route("openai", "fixture-second") is not None
    assert gateway.route("openai", "fixture-third") is None
    assert gateway.contains_credential("LocalFixtureA0" * 2)


@pytest.mark.parametrize(
    "value", [b"", b" " * 32, b"A" * 513, b"\xff" * 20, b"A" * 20 + b"\n"]
)
def test_invalid_file_is_rejected_without_allowlist_or_secret_echo(
    value, tmp_path, gateway_environment
):
    key = tmp_path / "key"
    key.write_bytes(value)
    key.chmod(0o600)
    gateway_environment.setenv(KEY_FILE_ENV, str(key))
    with pytest.raises(ValueError, match=KEY_FILE_ENV) as stopped:
        provider_gateway.load_gateway()
    assert str(key) not in str(stopped.value)
    assert "A" * 20 not in str(stopped.value)


def test_gateway_rejects_conflicting_or_missing_file(tmp_path, gateway_environment):
    key = tmp_path / "key"
    gateway_environment.setenv(KEY_FILE_ENV, str(key))
    gateway_environment.setenv(KEY_ENV, "")
    with pytest.raises(ValueError, match="Set only one"):
        provider_gateway.load_gateway()
    gateway_environment.delenv(KEY_ENV)
    with pytest.raises(ValueError, match="cannot be loaded") as stopped:
        provider_gateway.load_gateway()
    assert str(key) not in str(stopped.value)


@pytest.mark.skipif(os.name != "posix", reason="POSIX secret file modes")
def test_gateway_rejects_a_shared_key_file(tmp_path, gateway_environment):
    key = tmp_path / "key"
    key.write_text("LocalFixtureA0" * 2, encoding="ascii")
    key.chmod(0o640)
    gateway_environment.setenv(KEY_FILE_ENV, str(key))
    with pytest.raises(ValueError, match="private regular file"):
        provider_gateway.load_gateway()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX named pipes")
def test_gateway_rejects_a_named_pipe(tmp_path, gateway_environment):
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe, mode=0o600)
    gateway_environment.setenv(KEY_FILE_ENV, str(pipe))
    with pytest.raises(ValueError, match="private regular file"):
        provider_gateway.load_gateway()


class Wire:
    def __init__(self):
        self.requests = []
        self.transport = self
        self.closed = False

    def write(self, request):
        self.requests.append(request)

    async def drain(self):
        pass

    def abort(self):
        self.closed = True


def test_fixed_destination_and_text_only_request(monkeypatch):
    async def exercise():
        gateway = OpenAIGateway(frozenset({"fixture-model"}), "LocalFixtureA0" * 2)
        route = gateway.route("openai", "fixture-model")
        assert gateway.route("other", "fixture-model") is None
        assert gateway.route("openai", "unconfigured") is None
        response = json.dumps(
            {
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "synthetic reply"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 4},
            }
        ).encode()
        reader = asyncio.StreamReader()
        reader.feed_data(
            f"HTTP/1.1 200 OK\r\nContent-Length: {len(response)}\r\n\r\n".encode()
            + response
        )
        wire = Wire()

        async def connect():
            return reader, wire

        monkeypatch.setattr(provider_gateway, "_connect", connect)
        result = await gateway.complete(
            route,
            "synthetic question",
            20,
            deadline=asyncio.get_running_loop().time() + 5,
        )
        assert result.text == "synthetic reply"
        assert (result.input_tokens, result.output_tokens) == (10, 4)
        [request] = wire.requests
        head, _, body = request.partition(b"\r\n\r\n")
        assert head.startswith(
            b"POST /v1/chat/completions HTTP/1.0\r\nHost: api.openai.com\r\n"
        )
        assert json.loads(body) == {
            "model": "fixture-model",
            "messages": [{"role": "user", "content": "synthetic question"}],
            "max_completion_tokens": 20,
            "store": False,
        }
        assert wire.closed

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "response",
    [
        b"HTTP/1.1 307 Temporary Redirect\r\nLocation: https://example.invalid/\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nContent-Length: 65537\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\n\r\n",
        b"HTTP/1.1 200 OK\r\n\r\n" + b"x" * 65_537,
        b"",  # The fake stalls before the first response header.
        b"HTTP/1.1 200 OK\r\n" + b"X-Fixture: 1\r\n" * 101 + b"\r\n",
    ],
    ids=[
        "redirect",
        "declared-size",
        "encoding",
        "streamed-size",
        "timeout",
        "header-count",
    ],
)
def test_response_failure_closes_transport_and_never_retries(monkeypatch, response):
    async def exercise():
        gateway = OpenAIGateway(frozenset({"fixture-model"}), "LocalFixtureA0" * 2)
        reader = asyncio.StreamReader()
        reader.feed_data(response)
        wire = Wire()
        connections = 0

        async def connect():
            nonlocal connections
            connections += 1
            return reader, wire

        monkeypatch.setattr(provider_gateway, "_connect", connect)
        monkeypatch.setattr(provider_gateway, "TIMEOUT_SECONDS", 0.03)
        with pytest.raises(GatewayError):
            await gateway.complete(
                gateway.route("openai", "fixture-model"),
                "fixture",
                20,
                deadline=asyncio.get_running_loop().time() + 5,
            )
        assert connections == len(wire.requests) == 1
        assert wire.closed

    asyncio.run(exercise())


def test_tool_response_is_rejected():
    body = json.dumps(
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{"id": "fixture"}],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 4},
        }
    ).encode()
    with pytest.raises(GatewayError):
        provider_gateway._completion(body)


def _reply(content):
    return json.dumps(
        {
            "choices": [
                {
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 4},
        }
    ).encode()


@pytest.mark.parametrize("content", ["\\ud800", "ok \\udfff"])
def test_lone_surrogate_in_reply_is_rejected(content):
    body = _reply("X").replace(b"X", content.encode())
    assert b"\\ud" in body
    with pytest.raises(GatewayError):
        provider_gateway._completion(body)


def _records(*addresses):
    return [
        (
            socket.AF_INET6 if ":" in address else socket.AF_INET,
            socket.SOCK_STREAM,
            6,
            "",
            (address, 443),
        )
        for address in addresses
    ]


@pytest.mark.parametrize(
    "addresses",
    [
        ["127.0.0.1"],
        ["::1"],
        ["10.0.0.7"],
        ["192.168.1.1"],
        ["169.254.169.254"],
        ["::ffff:10.0.0.7"],
        ["::ffff:127.0.0.1"],
        ["2002:7f00:1::1"],
        ["2002:0a00:0007::1"],
        ["64:ff9b::7f00:1"],
        ["64:ff9b:1::a00:7"],
        ["2001:0:4136:e378:8000:63bf:3fff:fdd2"],
        ["fc00::1"],
        ["not-an-address"],
        ["8.8.8.8", "10.0.0.7"],
        ["10.0.0.7", "8.8.8.8"],
        ["2606:4700:4700::1111", "2002:7f00:1::1"],
    ],
)
def test_connect_rejects_non_public_answers(monkeypatch, addresses):
    async def exercise():
        async def lookup(*args, **kwargs):
            return _records(*addresses)

        async def open_connection(*args, **kwargs):
            raise AssertionError("connected to a rejected answer")

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
        monkeypatch.setattr(
            provider_gateway.asyncio, "open_connection", open_connection
        )
        with pytest.raises(GatewayError):
            await provider_gateway._connect()

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "address", ["104.18.7.192", "2606:4700:4700::1111"], ids=["ipv4", "ipv6"]
)
def test_connect_uses_the_literal_address_and_server_name(monkeypatch, address):
    async def exercise():
        calls = []

        async def lookup(*args, **kwargs):
            return _records(address)

        async def open_connection(host, port, **kwargs):
            calls.append((host, port, kwargs))
            return "reader", "writer"

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
        monkeypatch.setattr(
            provider_gateway.asyncio, "open_connection", open_connection
        )
        assert await provider_gateway._connect() == ("reader", "writer")
        [(host, port, options)] = calls
        assert (host, port) == (address, 443)
        assert options["server_hostname"] == "api.openai.com"
        assert options["flags"] == socket.AI_NUMERICHOST
        assert options["ssl"] is not None

    asyncio.run(exercise())


async def _send(gateway, prompt="fixture", *, seconds=5.0, route=None):
    """Call the gateway the way the routes do, sharing one deadline with it."""
    deadline = asyncio.get_running_loop().time() + seconds
    async with asyncio.timeout_at(deadline):
        return await gateway.complete(
            route or gateway.route("openai", "fixture-model"),
            prompt,
            20,
            deadline=deadline,
        )


def _gateway():
    return OpenAIGateway(frozenset({"fixture-model"}), "LocalFixtureA0" * 2)


@pytest.mark.parametrize("problem", ["route", "credential"])
def test_refused_before_connecting_is_not_charged(monkeypatch, problem):
    async def exercise():
        async def connect():
            raise AssertionError("connected for a refused request")

        monkeypatch.setattr(provider_gateway, "_connect", connect)
        with pytest.raises(RequestNotCharged):
            if problem == "route":
                disabled = Route("openai", "unconfigured", "https://example.invalid/")
                await _send(_gateway(), route=disabled)
            else:
                await _send(_gateway(), "LocalFixtureA0" * 2)

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "failure",
    [
        socket.gaierror("no such host"),
        ConnectionRefusedError(),
        ssl.SSLCertVerificationError("untrusted"),
        TimeoutError(),
        "private-address",
        "stalled",
    ],
    ids=["dns", "refused", "tls", "socket-timeout", "destination", "stalled"],
)
def test_connect_failure_is_not_charged(monkeypatch, failure):
    async def exercise():
        async def lookup(*args, **kwargs):
            if isinstance(failure, socket.gaierror):
                raise failure
            address = "10.0.0.7" if failure == "private-address" else "8.8.8.8"
            return _records(address)

        async def open_connection(*args, **kwargs):
            if failure == "stalled":
                await asyncio.sleep(30)
            raise failure

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
        monkeypatch.setattr(
            provider_gateway.asyncio, "open_connection", open_connection
        )
        with pytest.raises(RequestNotCharged):
            # Timers closer than the clock resolution fire together.
            await _send(_gateway(), seconds=2.0)

    asyncio.run(exercise())


class FaultyWire(Wire):
    def __init__(self, fail):
        super().__init__()
        self.fail = fail

    def write(self, request):
        super().write(request)
        if self.fail == "write":
            raise ConnectionResetError

    async def drain(self):
        if self.fail == "drain":
            raise ConnectionResetError


def _exchange(monkeypatch, reply, *, fail=None, ended=True):
    async def exercise():
        reader = asyncio.StreamReader()
        reader.feed_data(reply)
        if ended:
            reader.feed_eof()
        wire = FaultyWire(fail)

        async def connect():
            return reader, wire

        monkeypatch.setattr(provider_gateway, "_connect", connect)
        try:
            await _send(_gateway(), seconds=1.0)
        finally:
            assert len(wire.requests) == 1
            assert wire.closed

    asyncio.run(exercise())


@pytest.mark.parametrize("status", [401, 403, 404, 429])
@pytest.mark.parametrize(
    "rest",
    [b"\r\n\r\n", b" Refused\r\nRetry-After: 1\r\n\r\n{}", b" Refused\r\nX-Cut"],
    ids=["bare", "headers", "truncated-headers"],
)
def test_provider_refusal_is_not_charged(monkeypatch, status, rest):
    with pytest.raises(RequestNotCharged):
        _exchange(monkeypatch, b"HTTP/1.1 %d" % status + rest)


@pytest.mark.parametrize(
    ("reply", "options"),
    [
        (b"HTTP/1.1 400 Bad Request\r\n\r\n", {}),
        (b"HTTP/1.1 408 Request Timeout\r\n\r\n", {}),
        (b"HTTP/1.1 500 Internal Server Error\r\n\r\n", {}),
        (b"HTTP/1.1 503 Service Unavailable\r\n\r\n", {}),
        (b"HTTP/1.1 4010 Odd\r\n\r\n", {}),
        (b"HTTP/1.1 401 Unauthorized", {}),
        (b"", {}),
        (b"", {"ended": False}),
        (b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\n{", {}),
        (b"HTTP/1.1 200 OK\r\nX-Fill: " + b"a" * 17_000 + b"\r\n\r\n", {}),
        (b"", {"fail": "write"}),
        (b"", {"fail": "drain"}),
    ],
    ids=[
        "400",
        "408",
        "500",
        "503",
        "four-digits",
        "partial-status",
        "closed",
        "timeout",
        "truncated-body",
        "long-headers",
        "write",
        "drain",
    ],
)
def test_failure_after_writing_stays_unknown(monkeypatch, reply, options):
    with pytest.raises((GatewayError, TimeoutError)) as stopped:
        _exchange(monkeypatch, reply, **options)
    assert not isinstance(stopped.value, RequestNotCharged)
