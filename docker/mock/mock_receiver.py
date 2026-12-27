#!/usr/bin/env python3
"""A tar1090 / dump1090-fa receiver for the end-to-end tests.

Serves the aircraft list in /srv/data/aircraft.json (tests/fixtures/data) at the two paths
real receivers use, on two ports (8080 and 8081), so a test can tell which host:port
and path the add-on asked for. It behaves the way the test asks, and keeps a log of
every request it served, which is the oracle: the tests read what the add-on really
sent here, never what the add-on says it did.

  GET  /data/aircraft.json, /dump1090-fa/data/aircraft.json   the receiver
  GET  /__mock/requests     JSON list of the receiver requests so far
                            ({"t", "port", "path", "host", "accept"}), oldest first
  POST /__mock/mode         body {"mode": "..."}; "ok" (default), "http500", "garbage"
                            (200, not JSON), "slow" (answers after 6 s), "list" (JSON that
                            is a list, not an object), "badaircraft" (aircraft is a string), "badentry" (one aircraft entry is a string)
  POST /__mock/reset        clears the log and the mode

Any other path answers 404, like a receiver with another layout, so a wrong path
cannot be mistaken for a working one.
"""
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FIXTURE = "/srv/data/aircraft.json"
PATHS = ("/data/aircraft.json", "/dump1090-fa/data/aircraft.json")
PORTS = (8080, 8081)
SLOW_SECONDS = 6

LOCK = threading.Lock()
STATE = {"mode": "ok", "log": []}


class Handler(BaseHTTPRequestHandler):
    server_version = "mock-receiver"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.server.server_port, fmt % args))

    def _send(self, status, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/__mock/requests":
            with LOCK:
                return self._send(200, list(STATE["log"]))
        if path not in PATHS:
            return self._send(404, {"error": "not found"})
        with LOCK:
            mode = STATE["mode"]
            STATE["log"].append({
                "t": time.time(), "port": self.server.server_port, "path": path,
                "host": self.headers.get("Host", ""), "accept": self.headers.get("Accept", ""),
            })
        if mode == "http500":
            return self._send(500, {"error": "boom"})
        if mode == "garbage":
            return self._send(200, b"<html>not json</html>", "text/html")
        if mode == "slow":
            time.sleep(SLOW_SECONDS)
        if mode == "list":
            return self._send(200, [])
        with open(FIXTURE, "rb") as fh:
            payload = json.loads(fh.read())
        if mode == "badaircraft":
            payload["aircraft"] = "none"
        if mode == "badentry":
            payload["aircraft"].append("not an aircraft")
        return self._send(200, payload)

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        if path == "/__mock/mode":
            with LOCK:
                STATE["mode"] = json.loads(body or b"{}").get("mode", "ok")
            return self._send(200, {"mode": STATE["mode"]})
        if path == "/__mock/reset":
            with LOCK:
                STATE["mode"], STATE["log"] = "ok", []
            return self._send(200, {"mode": "ok"})
        return self._send(404, {"error": "not found"})


def main():
    servers = [ThreadingHTTPServer(("0.0.0.0", p), Handler) for p in PORTS]
    for s in servers[1:]:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    servers[0].serve_forever()


if __name__ == "__main__":
    main()
