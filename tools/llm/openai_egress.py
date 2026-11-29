"""Private Responses-only egress. Never give upstream API keys to a worker."""

import json
import os
from http.client import HTTPSConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOST = "api.openai.com"
KEY_FILE = Path("/run/secrets/openai-key")
MAX_BODY = 64 * 1024 * 1024


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/healthz":
            return self.send_error(404)
        self.send_response(204)
        self.end_headers()

    def do_POST(self):
        # Do not proxy caller-selected hosts, redirects, authorization or headers.
        if self.path != "/v1/responses":
            return self.send_error(404)
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if not 0 < length <= MAX_BODY or self.headers.get("Transfer-Encoding"):
            return self.send_error(411)
        body = self.rfile.read(length)
        try:
            request = json.loads(body)
            if not isinstance(request, dict) or request.get("model") not in self.server.models:
                return self.send_error(403, "Model not assigned to this route")
        except (ValueError, TypeError):
            return self.send_error(400)
        remote = HTTPSConnection(HOST, timeout=600)
        sent = False
        try:
            remote.request(
                "POST",
                "/v1/responses",
                body,
                headers={
                    "Authorization": "Bearer " + self.server.api_key,
                    "Content-Type": "application/json",
                    "Accept": self.headers.get("Accept", "text/event-stream"),
                },
            )
            res = remote.getresponse()
            self.send_response(res.status)
            self.send_header("Content-Type", res.getheader("Content-Type", "application/json"))
            self.end_headers()
            sent = True
            while chunk := res.read1(65536):
                self.wfile.write(chunk)
                self.wfile.flush()
        except (OSError, HTTPException):
            if not sent:
                self.send_error(502)
        finally:
            remote.close()


if __name__ == "__main__":
    key = KEY_FILE.read_text().strip()
    if not key or any(c.isspace() for c in key):
        raise SystemExit("invalid OpenAI credential file")
    with ThreadingHTTPServer(("0.0.0.0", 4180), Handler) as server:
        server.models = frozenset(json.loads(os.environ["OPENAI_ALLOWED_MODELS"]))
        if not server.models:
            raise SystemExit("empty OpenAI model allow-list")
        server.api_key = key
        server.serve_forever()
