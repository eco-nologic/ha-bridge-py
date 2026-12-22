"""Tiny mock HTTP backend for smoke-testing ha-bridge-py (returns 200 for everything).

Temporary helper for live UI testing; safe to delete.

Classes:
    Handler: Request handler that answers every method with "ok" / 200.
        _ok: Send a 200 response with body b"ok" (also aliased to all do_* methods).
        log_message: Log one request line (method + path) instead of stderr spam.
"""

import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

logging.basicConfig(level=logging.INFO, format="%(asctime)s mock-backend: %(message)s")


class Handler(BaseHTTPRequestHandler):
    def _ok(self):
        """Reply to any request with HTTP 200 and body b"ok"."""
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # All HTTP verbs point at the same trivial responder.
    do_GET = do_POST = do_PUT = do_DELETE = _ok

    def log_message(self, fmt, *args):
        """Override the default stderr logging with a compact INFO line."""
        logging.info("%s %s", self.command, self.path)


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 8126), Handler).serve_forever()