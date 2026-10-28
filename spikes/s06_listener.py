"""Webhook listener spike (s06_listener).

Accepts POST /api/webhooks/git-event with HMAC-SHA256 verification.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import http.server
import sys
import time
from pathlib import Path


class WebhookHandler(http.server.BaseHTTPRequestHandler):
    secret: str = ""
    out_file: Path = Path("webhook_events.jsonl")

    def log_message(self, format: str, *args: object) -> None:
        # Suppress console logging during webhook tests
        _ = (format, args)

    def do_POST(self) -> None:
        if self.path != "/api/webhooks/git-event":
            self.send_response(404)
            self.end_headers()
            return

        try:
            content_length = int(self.headers.get("Content-Length", 0))
        except (ValueError, TypeError):
            content_length = 0

        body = self.rfile.read(content_length)
        expected_sig = hmac.new(
            self.secret.encode("utf-8"), body, hashlib.sha256
        ).hexdigest()
        received_sig = self.headers.get("X-Gladron-Signature", "").strip()

        if hmac.compare_digest(expected_sig, received_sig):
            try:
                self.out_file.parent.mkdir(parents=True, exist_ok=True)
                line = body.decode("utf-8", errors="replace").strip()
                with open(self.out_file, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"status":"ok"}\n')
            except OSError:
                self.send_response(500)
                self.end_headers()
        else:
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":"unauthorized"}\n')


def serve(port: int, secret: str, out_file: Path, stop_after_s: float) -> None:
    WebhookHandler.secret = secret
    WebhookHandler.out_file = out_file

    server = http.server.HTTPServer(("127.0.0.1", port), WebhookHandler)
    server.timeout = 0.5
    start_time = time.perf_counter()

    try:
        while time.perf_counter() - start_time < stop_after_s:
            server.handle_request()
    finally:
        server.server_close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Gladron git webhook listener")
    parser.add_argument("--port", type=int, default=8420, help="Port to listen on")
    parser.add_argument("--secret", type=str, required=True, help="HMAC shared secret")
    parser.add_argument("--out", type=Path, required=True, help="Output file to append events")
    parser.add_argument("--seconds", type=float, default=10.0, help="Timeout in seconds before exiting")
    args = parser.parse_args()

    serve(
        port=args.port,
        secret=args.secret,
        out_file=args.out,
        stop_after_s=args.seconds,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
