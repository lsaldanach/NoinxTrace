"""Round-robin TCP entry for the local replica test stack. Not a load balancer.

It forwards bytes unchanged, without TLS, limits, health checks or client
address headers. Use it only on loopback to exercise two API containers.
"""

import asyncio
import itertools

BACKENDS = (("api", 8000), ("api-replica", 8000))


async def _copy(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
    except OSError:
        writer.close()


def handler(backends):
    turns = itertools.cycle(range(len(backends)))

    async def handle(reader, writer):
        first = next(turns)
        # A backend that refuses the connection is skipped; nothing was sent yet.
        for offset in range(len(backends)):
            try:
                upstream = await asyncio.open_connection(
                    *backends[(first + offset) % len(backends)]
                )
                break
            except OSError:
                continue
        else:
            writer.close()
            return
        try:
            await asyncio.gather(
                _copy(reader, upstream[1]), _copy(upstream[0], writer)
            )
        finally:
            upstream[1].close()
            writer.close()

    return handle


async def main():
    server = await asyncio.start_server(handler(BACKENDS), "0.0.0.0", 8002)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
