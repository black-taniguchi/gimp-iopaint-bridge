#!/usr/bin/env python3
"""Minimal fake IOPaint server for testing the plug-in client logic.

Implements just enough of the IOPaint 1.6 API:
  GET  /api/v1/model         -> {"name": "lama"}
  GET  /api/v1/server-config -> {}
  POST /api/v1/inpaint       -> validates base64 image/mask, echoes image
"""
import argparse
import base64
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/v1/model":
            self._send(200, json.dumps({"name": "lama"}).encode())
        elif self.path == "/api/v1/server-config":
            self._send(200, b"{}")
        else:
            self._send(404, b"{}")

    def do_POST(self):
        if self.path != "/api/v1/inpaint":
            self._send(404, b"{}")
            return
        length = int(self.headers.get("Content-Length", 0))
        try:
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            image = base64.b64decode(req["image"])
            mask = base64.b64decode(req["mask"])
            assert image.startswith(b"\x89PNG"), "image is not PNG"
            assert mask.startswith(b"\x89PNG"), "mask is not PNG"
            assert req.get("hd_strategy") in ("Original", "Resize", "Crop")
        except Exception as e:
            self._send(400, json.dumps({"detail": str(e)}).encode())
            return
        # Echo the image back as the "inpainted" result.
        self._send(200, image, ctype="image/png")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=9199)
    args = ap.parse_args()
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()
