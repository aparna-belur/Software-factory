"""Tests for the Factory Floor reporter: message shapes, auth header, timer, and 'never crash the factory'."""
import http.server
import json
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from factory import report                                    # noqa: E402
from factory.report import Credentials, FactoryFloor          # noqa: E402

STAGES = ["requirements", "design", "develop", "test", "deploy"]


class Receiver:
    """A local stand-in for the Factory Floor endpoint; records every POST."""

    def __init__(self, code=202):
        self.got, outer = [], self

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.got.append((dict(self.headers), body))
                self.send_response(code)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1/events"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def snap(**kw):
    base = {"stage": "requirements", "status": "working", "now": "agreeing the requirement"}
    return lambda: {**base, **kw}


class FloorTests(unittest.TestCase):
    def setUp(self):
        self.rx = Receiver()
        self.addCleanup(self.rx.close)

    def floor(self, snapshot=None, header="Authorization", **kw):
        return FactoryFloor(self.rx.url, Credentials("tok123", header), snapshot or snap(), stages=STAGES, **kw)

    def test_start_sends_pipeline_then_heartbeat_with_bearer_token(self):
        f = self.floor()
        f.start()
        f.stop()
        (h0, b0), (h1, b1) = self.rx.got[:2]
        self.assertEqual(b0["type"], "pipeline")
        self.assertEqual(b0["stages"], STAGES)
        self.assertEqual(b0["stage"], "requirements")
        self.assertEqual(b1["type"], "heartbeat")
        self.assertEqual(b1["status"], "working")
        self.assertEqual(h0["Authorization"], "Bearer tok123")
        self.assertEqual(h0["Content-Type"], "application/json")

    def test_custom_header_carries_the_raw_token(self):
        f = self.floor(header="X-Team-Token")
        f.heartbeat()
        headers, _ = self.rx.got[0]
        self.assertEqual(headers["X-Team-Token"], "tok123")
        self.assertNotIn("Authorization", headers)

    def test_heartbeats_repeat_on_the_timer(self):
        f = self.floor(interval=1)
        f.start()
        time.sleep(2.4)
        f.stop()
        beats = [b for _, b in self.rx.got if b["type"] == "heartbeat"]
        self.assertGreaterEqual(len(beats), 3)  # one at start + at least two from the timer

    def test_stage_change_is_sent_straight_away_but_only_on_change(self):
        state = {"stage": "requirements", "status": "working"}
        f = self.floor(lambda: dict(state))
        f.heartbeat()
        f.notify_change()                      # nothing changed
        state["stage"] = "design"
        f.notify_change()
        state["status"] = "waiting_on_human"
        f.notify_change()
        types = [(b["type"], b["stage"], b["status"]) for _, b in self.rx.got]
        self.assertEqual(types, [("heartbeat", "requirements", "working"),
                                 ("stage_change", "design", "working"),
                                 ("stage_change", "design", "waiting_on_human")])

    def test_done_is_last_stage_and_keeps_optional_fields_out_when_empty(self):
        f = self.floor(snap(stage="done", status="done", progress=None))
        f.done("complete; 5/5 tests passing")
        _, b = self.rx.got[0]
        self.assertEqual((b["type"], b["stage"], b["status"]), ("done", "deploy", "done"))
        self.assertNotIn("progress", b)
        self.assertEqual(b["message"], "complete; 5/5 tests passing")

    def test_unknown_stage_and_long_text_are_made_valid(self):
        f = self.floor(snap(stage="setup", now="x" * 500))
        f.heartbeat()
        _, b = self.rx.got[0]
        self.assertEqual(b["stage"], "requirements")
        self.assertEqual(len(b["now"]), 200)

    def test_errors_never_raise_and_never_leak_the_token(self):
        errors = []
        f = FactoryFloor("http://127.0.0.1:1/v1/events", Credentials("tok123"), snap(), stages=STAGES,
                         timeout=1, on_error=errors.append)
        self.assertFalse(f.heartbeat())
        self.assertEqual(len(errors), 1)
        self.assertNotIn("tok123", errors[0])

    def test_http_error_is_reported_not_raised(self):
        self.rx.close()
        rx = Receiver(code=401)
        self.addCleanup(rx.close)
        errors = []
        f = FactoryFloor(rx.url, Credentials("bad"), snap(), stages=STAGES, on_error=errors.append)
        self.assertFalse(f.heartbeat())
        self.assertIn("401", errors[0])

    def test_stays_under_the_rate_limit(self):
        f = self.floor()
        sent = [f.heartbeat() for _ in range(40)]
        self.assertLessEqual(sum(sent), 28)


class CredentialTests(unittest.TestCase):
    def test_env_wins_and_nothing_is_asked(self):
        with mock.patch.dict("os.environ", {report.TOKEN_ENV: "t", report.HEADER_ENV: "X-K"}):
            c = report.ask_credentials(lambda p: self.fail("asked"))
        self.assertEqual((c.token, c.header), ("t", "X-K"))

    def test_asks_only_for_the_token_when_missing(self):
        with mock.patch.dict("os.environ", {report.TOKEN_ENV: "", report.HEADER_ENV: ""}):
            c = report.ask_credentials(lambda p: " secret ")
            blank = report.ask_credentials(lambda p: "")
        self.assertEqual((c.token, c.header), ("secret", "Authorization"))
        self.assertIsNone(blank)

    def test_repo_url_credentials_are_stripped(self):
        self.assertEqual(report._safe_url("https://user:pw@github.com/a/b.git"), "https://github.com/a/b.git")
        self.assertEqual(report._safe_url("git@github.com:a/b.git"), "")


if __name__ == "__main__":
    unittest.main()
