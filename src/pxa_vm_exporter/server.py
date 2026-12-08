"""Minimal HTTP server exposing /metrics."""

from __future__ import annotations

import logging
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from prometheus_client import CONTENT_TYPE_LATEST

log = logging.getLogger(__name__)

INDEX = b"""<html><head><title>pxa-vm-exporter</title></head>
<body><h1>pxa-vm-exporter</h1><p><a href="/metrics">/metrics</a></p></body></html>
"""


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 16


def make_server(address: str, port: int, exporter) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        server_version = "pxa-vm-exporter"
        protocol_version = "HTTP/1.1"  # keep-alive: Prometheus reuses one connection per target
        timeout = 60  # idle connections are dropped after this; must exceed the 15 s scrape interval

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/metrics":
                try:
                    body = exporter.render()
                except Exception:
                    log.exception("collection failed")
                    self._send(500, b"collection failed\n", "text/plain; charset=utf-8")
                    return
                self._send(200, body, CONTENT_TYPE_LATEST)
            elif path == "/-/healthy":
                self._send(200, b"OK\n", "text/plain; charset=utf-8")
            elif path == "/":
                self._send(200, INDEX, "text/html; charset=utf-8")
            else:
                self._send(404, b"not found\n", "text/plain; charset=utf-8")

        def log_message(self, fmt, *args) -> None:
            log.debug("%s %s", self.address_string(), fmt % args)

    server_cls = _Server
    if ":" in address:
        class _Server6(_Server):
            address_family = socket.AF_INET6
        server_cls = _Server6
    return server_cls((address, port), Handler)
