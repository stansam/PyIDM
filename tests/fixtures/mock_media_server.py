"""Path-aware HTTP test server serving a configurable set of routes.

Unlike `mock_http_server.py`'s `MockHttpHandler` (one fixed payload at every
path, used for plain range-request tests), HLS/DASH backend tests need a
fake manifest at one path and distinct fake segment bodies at others — this
server dispatches by the request path instead.
"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from typing_extensions import override


class MockMediaServer:
    """Serves `routes: dict[str, bytes]` (path -> body) from a background thread.

    `routes` can be mutated live (e.g. to simulate a live HLS playlist
    growing new segments between polls) since the handler reads from the
    same dict instance on every request.
    """

    def __init__(self, routes: dict[str, bytes] | None = None, port: int = 0) -> None:
        self.routes: dict[str, bytes] = routes if routes is not None else {}
        self.request_paths: list[str] = []
        routes_ref = self.routes
        request_paths_ref = self.request_paths

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
                request_paths_ref.append(self.path)
                body = routes_ref.get(self.path)
                if body is None:
                    self.send_response(404)
                    self.end_headers()
                    return

                range_header = self.headers.get("Range")
                if range_header:
                    try:
                        val = range_header.replace("bytes=", "").strip()
                        parts = val.split("-")
                        start = int(parts[0])
                        end = int(parts[1]) if parts[1] else len(body) - 1
                    except (ValueError, IndexError):
                        start, end = 0, len(body) - 1
                    slice_data = body[start : end + 1]
                    self.send_response(206)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(slice_data)))
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(body)}")
                    self.end_headers()
                    self.wfile.write(slice_data)
                    return

                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        self._server = HTTPServer(("127.0.0.1", port), _Handler)
        self.port: int = self._server.server_port
        self.url: str = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
