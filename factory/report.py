"""Factory Floor reporting: a heartbeat every minute from the start of requirements, as in the reporting guide.

    POST <url>   Authorization: Bearer <team token>   Content-Type: application/json   (30 messages a minute max)

Messages: `pipeline` (the stage names, once at the start), `heartbeat` (every interval, even if nothing changed),
`stage_change` (straight away when the stage or status changes), `done` (compulsory, it is the finish time).
Reporting must never crash the factory: every error is caught, reported through `on_error` and swallowed.
The token is read from the environment (FACTORY_FLOOR_TOKEN) or asked for without echo; it is never logged.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urlsplit, urlunsplit

TOKEN_ENV = "FACTORY_FLOOR_TOKEN"
HEADER_ENV = "FACTORY_FLOOR_HEADER"      # optional: another header name; then the raw token is sent, no "Bearer "

WORKING, BLOCKED, WAITING, DONE = "working", "blocked", "waiting_on_human", "done"
_STATUSES = (WORKING, BLOCKED, WAITING, DONE)
_TIMEOUT = 5            # the guide: "a short timeout (about 5 seconds)"
_RATE_LIMIT = 28        # the server allows 30 a minute; stay below it
_MAX_TEXT = 200


@dataclass
class Credentials:
    token: str
    header: str = "Authorization"


def credentials_from_env() -> Credentials | None:
    token = os.environ.get(TOKEN_ENV, "").strip()
    return Credentials(token, os.environ.get(HEADER_ENV, "").strip() or "Authorization") if token else None


def ask_credentials(ask_secret: Callable[[str], str]) -> Credentials | None:
    """The environment wins; otherwise ask for the team token (hidden). A blank answer means no reporting."""
    creds = credentials_from_env()
    if creds:
        return creds
    token = (ask_secret("Factory Floor team token (blank = don't report): ") or "").strip()
    return Credentials(token, os.environ.get(HEADER_ENV, "").strip() or "Authorization") if token else None


def _safe_url(url: str) -> str:
    """An http(s) URL without any user:password part; anything else (ssh, scp-style, empty) gives ''."""
    parts = urlsplit((url or "").strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return ""
    host = parts.hostname + (f":{parts.port}" if parts.port else "")
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


def _clip(text, n: int = _MAX_TEXT) -> str:
    return re.sub(r"\s+", " ", str(text)).strip()[:n]


class FactoryFloor:
    """Sends the guide's messages. `snapshot()` returns the current numbers as a dict (stage, status, now, ...)."""

    def __init__(self, url: str, creds: Credentials, snapshot: Callable[[], dict], *, stages: list[str],
                 interval: float = 60, timeout: float = _TIMEOUT, on_error: Callable[[str], None] | None = None):
        self.url, self.creds, self.snapshot = url, creds, snapshot
        self.stages = [_clip(s, 30) for s in stages][:20]
        self.interval, self.timeout, self.on_error = max(0.5, float(interval)), timeout, on_error
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._sent: deque[float] = deque()
        self._last: tuple[str, str] | None = None     # (stage, status) the server last heard

    # ------------------------------------------------------------------------------------ public
    def start(self) -> None:
        """Pipeline first, then a heartbeat now, then one every `interval` seconds on a timer thread."""
        if self._thread:
            return
        self._send({"type": "pipeline", "stages": self.stages, **self._current()})
        self.heartbeat()
        self._thread = threading.Thread(target=self._loop, name="factory-floor-heartbeat", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=self.timeout + 1)

    def heartbeat(self) -> bool:
        return self._send({"type": "heartbeat", **self._snapshot_body()})

    def notify_change(self) -> bool:
        """Send a stage_change straight away, but only if the stage or status differs from what was last sent."""
        try:
            now = self._current()
        except Exception as e:  # noqa: BLE001
            self._error(f"snapshot failed: {e}")
            return False
        if self._last == (now["stage"], now["status"]):
            return False
        return self._send({"type": "stage_change", **self._snapshot_body()})

    def done(self, message: str = "") -> bool:
        """The compulsory final message. It is the finish time, so the rate limit never holds it back."""
        body = self._snapshot_body()
        body.update(stage=self.stages[-1], status=DONE)
        if message:
            body["message"] = _clip(message)
        return self._send({"type": "done", **body}, force=True)

    # ----------------------------------------------------------------------------------- internals
    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            self.heartbeat()

    def _current(self) -> dict:
        snap = self.snapshot() or {}
        stage = str(snap.get("stage", "")).strip().lower()
        by_lower = {s.lower(): s for s in self.stages}
        status = str(snap.get("status", WORKING)).strip().lower()
        return {"stage": by_lower.get(stage, self.stages[0]), "status": status if status in _STATUSES else WORKING}

    def _snapshot_body(self) -> dict:
        try:
            snap = self.snapshot() or {}
            body = self._current()
        except Exception as e:  # noqa: BLE001  (a broken snapshot must not stop the heartbeat)
            self._error(f"snapshot failed: {e}")
            return {"stage": self.stages[0], "status": WORKING}
        if snap.get("now"):
            body["now"] = _clip(snap["now"])
        for key in ("progress", "tests", "agents_active", "human_interventions", "usage"):
            if snap.get(key) is not None:
                body[key] = snap[key]
        links = {k: v for k, v in (snap.get("links") or {}).items() if v}
        if links:
            body["links"] = dict(list(links.items())[:5])
        return body

    def _send(self, body: dict, force: bool = False) -> bool:
        with self._lock:
            t = time.monotonic()
            while self._sent and t - self._sent[0] > 60:
                self._sent.popleft()
            if len(self._sent) >= _RATE_LIMIT and not force:
                return False
            self._sent.append(t)
        value = self.creds.token if self.creds.header.lower() != "authorization" else f"Bearer {self.creds.token}"
        req = urllib.request.Request(
            self.url, data=json.dumps(body).encode("utf-8"), method="POST",
            headers={self.creds.header: value, "Content-Type": "application/json",
                     "User-Agent": "software-factory/1.0"})   # Cloudflare blocks urllib's default agent (403 / 1010)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                ok = 200 <= r.status < 300
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read(300).decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                pass
            self._error(f"Factory Floor answered HTTP {e.code} to a {body['type']}: {_clip(detail, 150)}")
            return False
        except Exception as e:  # noqa: BLE001  (URLError, timeout, anything: never crash the factory)
            self._error(f"Factory Floor unreachable for a {body['type']}: {type(e).__name__}")
            return False
        if ok:
            self._last = (body.get("stage", ""), body.get("status", ""))
        return ok

    def _error(self, message: str) -> None:
        message = message.replace(self.creds.token, "***") if self.creds.token else message
        if self.on_error:
            try:
                self.on_error(message)
            except Exception:  # noqa: BLE001
                pass
