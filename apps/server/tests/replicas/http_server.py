"""Test-only HTTP/1.1 transport for a real ASGI process using locked h11."""

import asyncio
import contextlib
import os
from urllib.parse import unquote

import h11

from app.main import create_app
from app.provider_gateway import Completion, Route


async def _receive_event(reader, protocol):
    while (event := protocol.next_event()) is h11.NEED_DATA:
        protocol.receive_data(await reader.read(65536))
    return event


async def _serve_request(app, reader, writer):
    protocol = h11.Connection(h11.SERVER)
    try:
        request = await _receive_event(reader, protocol)
        if not isinstance(request, h11.Request):
            return
        path, _, query = request.target.partition(b"?")
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": request.method.decode("ascii"),
            "scheme": "http",
            "path": unquote(path.decode("ascii")),
            "raw_path": path,
            "query_string": query,
            "headers": list(request.headers),
            "server": writer.get_extra_info("sockname"),
            "client": writer.get_extra_info("peername"),
        }
        ended = False

        async def receive():
            nonlocal ended
            if ended:
                await reader.read()
                return {"type": "http.disconnect"}
            event = await _receive_event(reader, protocol)
            if isinstance(event, h11.Data):
                return {
                    "type": "http.request",
                    "body": bytes(event.data),
                    "more_body": True,
                }
            ended = True
            if not isinstance(event, h11.EndOfMessage):
                return {"type": "http.disconnect"}
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                headers = [*message["headers"], (b"connection", b"close")]
                writer.write(
                    protocol.send(
                        h11.Response(status_code=message["status"], headers=headers)
                    )
                )
            else:
                writer.write(protocol.send(h11.Data(data=message.get("body", b""))))
                if not message.get("more_body"):
                    writer.write(protocol.send(h11.EndOfMessage()))
            await writer.drain()

        await app(scope, receive, send)
        # A refusal can leave the request unread. Closing then would reset the
        # connection and lose the response, so read what is left first.
        writer.write_eof()
        await asyncio.wait_for(reader.read(), timeout=1)
    except (ConnectionError, asyncio.TimeoutError, h11.RemoteProtocolError):  # noqa: UP041
        pass
    finally:
        writer.close()
        with contextlib.suppress(ConnectionError):
            await writer.wait_closed()


def record_send():
    with open(os.environ["REPLICA_SENDS_FILE"], "a", encoding="ascii") as sends:
        sends.write("send\n")


class FakeGateway:
    """A provider double. It records each send in a file and calls nothing."""

    def route(self, provider, model):
        if (provider, model) == ("openai", "fixture-model"):
            return Route(provider, model, "https://example.invalid/model")
        return None

    def contains_credential(self, text):
        return False

    async def complete(self, route, prompt, max_output_tokens, *, deadline):
        record_send()
        await asyncio.sleep(float(os.environ["REPLICA_PROVIDER_SECONDS"]))
        return Completion("synthetic answer", 20, 4)


async def main():
    app = create_app(replay_gateway=FakeGateway())
    async with app.router.lifespan_context(app):
        server = await asyncio.start_server(
            lambda reader, writer: _serve_request(app, reader, writer), "127.0.0.1", 0
        )
        async with server:
            print(server.sockets[0].getsockname()[1], flush=True)
            await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
