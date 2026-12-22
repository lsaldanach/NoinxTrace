"""Loopback ingest double: acknowledges every batch, optionally late."""

import argparse
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _Handler(BaseHTTPRequestHandler):
    delay = 0.0

    def do_POST(self) -> None:
        batch = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        time.sleep(self.delay)
        body = json.dumps(
            {
                "batch_id": batch["batch_id"],
                "accepted": len(batch["spans"]),
                "duplicates": 0,
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_) -> None:
        pass

    def handle(self) -> None:
        try:
            super().handle()
        except (ConnectionError, ValueError, KeyError):
            pass  # The exporter aborts attempts when it shuts down.


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--delay", type=float, default=0.0)
    args = parser.parse_args()
    _Handler.delay = args.delay
    server = ThreadingHTTPServer(("127.0.0.1", args.port), _Handler)
    print(server.server_address[1], flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
