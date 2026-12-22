"""Tiny mock HTTP backend for smoke-testing ha-bridge-py (returns 200 for everything).

Temporary helper for live UI testing; safe to delete.
"""

import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

logging.basicConfig(level=logging.INFO, format="%(asctime)s mock-backend: %(message)s")


class Handler(BaseHTTPRequestHandler):
    def _ok(self):
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_DELETE = _ok

    def log_message(self, fmt, *args):
        logging.info("%s %s", self.command, self.path)


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 8126), Handler).serve_forever()