import asyncio
import json
import socket

import pytest

from app import provider_gateway
from app.provider_gateway import GatewayError, OpenAIGateway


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
