"""Dummy heartbeat receiver for local testing. Standard library only.

    python tools/dummy_heartbeat_server.py              # listens on http://127.0.0.1:8099
    python tools/dummy_heartbeat_server.py --port 9000 --expect 60

Point the sender at it (any path works), e.g. http://127.0.0.1:8099/heartbeat.
Every request is printed with the gap since the previous one, so you can see at a glance whether the
beat really arrives once a minute. GET /beats returns everything received so far as JSON.
"""
from __future__ import annotations

import argparse
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BEATS: list[dict] = []
EXPECT = 60.0


class Handler(BaseHTTPRequestHandler):
    def _reply(self, code: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle(self) -> None:
        if self.command == "GET" and self.path == "/beats":
            return self._reply(200, {"count": len(BEATS), "beats": BEATS})
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8", "replace") if n else ""
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = raw
        now = time.time()
        gap = now - BEATS[-1]["at"] if BEATS else None
        headers = {k: ("***" if k.lower() in ("authorization", "x-api-key") else v) for k, v in self.headers.items()}
        BEATS.append({"at": now, "method": self.command, "path": self.path, "headers": headers, "body": body})
        flag = ""
        if gap is not None and gap > EXPECT * 1.5:
            flag = f"  <-- LATE (expected ~{EXPECT:.0f}s)"
        elif gap is not None and gap < EXPECT * 0.5:
            flag = f"  <-- EARLY (expected ~{EXPECT:.0f}s)"
        gap_txt = "first beat" if gap is None else f"+{gap:.1f}s"
        print(f"[{time.strftime('%H:%M:%S')}] #{len(BEATS)} {self.command} {self.path}  {gap_txt}{flag}")
        print(f"    body: {json.dumps(body) if body is not None else '(empty)'}", flush=True)
        self._reply(200, {"ok": True, "received": len(BEATS)})

    do_GET = do_POST = do_PUT = do_PATCH = _handle

    def log_message(self, *args) -> None:  # silence the default access log
        pass


def main() -> None:
    global EXPECT
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8099)
    p.add_argument("--expect", type=float, default=60.0, help="expected seconds between beats (default 60)")
    a = p.parse_args()
    EXPECT = a.expect
    print(f"Dummy heartbeat server on http://{a.host}:{a.port}  (expecting a beat every {EXPECT:.0f}s). Ctrl+C to stop.")
    try:
        ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()
    except KeyboardInterrupt:
        print(f"\nStopped after {len(BEATS)} beat(s).")


if __name__ == "__main__":
    main()
