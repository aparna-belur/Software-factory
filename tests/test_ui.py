"""Tests for the browser UI: repo access (clone / fork / credentials) and the workflow + HTTP layer."""
import http.client
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from factory import repo_access                                              # noqa: E402
from factory.repo_access import Credentials, NeedsCredentials, RepoError     # noqa: E402
from factory.ui import Workflow, make_server                                 # noqa: E402

NO_TOKEN_ENV = {"GITHUB_TOKEN": "", "GH_TOKEN": ""}


def make_bare_repo(tmp: Path) -> Path:
    """A tiny local git repo to stand in for a remote."""
    src = tmp / "src"
    src.mkdir()
    ident = ["-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q"], cwd=src, check=True)
    (src / "a.txt").write_text("hello", encoding="utf-8")
    subprocess.run(["git", *ident, "add", "-A"], cwd=src, check=True)
    subprocess.run(["git", *ident, "commit", "-q", "-m", "init"], cwd=src, check=True)
    return src


class FakeServer:
    """A throwaway local HTTP server; `handler(self)` answers each request, and requests are recorded."""

    def __init__(self, handler):
        self.requests = []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def do_any(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                outer.requests.append((self.command, self.path, dict(self.headers)))
                handler(self)

            do_GET = do_POST = do_any

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def reply(h, code, body=b"", headers=None):
    h.send_response(code)
    for k, v in (headers or {}).items():
        h.send_header(k, v)
    h.send_header("Content-Length", str(len(body)))
    h.end_headers()
    h.wfile.write(body)


class UrlTests(unittest.TestCase):
    def test_validate_url(self):
        ok = repo_access.validate_url
        self.assertEqual(ok(" https://github.com/o/r "), "https://github.com/o/r")
        ok("git@github.com:o/r.git")
        for bad in ("", "--upload-pack=calc", "C:\\work\\repo", "/tmp/repo", "ext::sh -c id", "file:///x", "https://a b"):
            with self.assertRaises(RepoError, msg=bad):
                ok(bad)

    def test_parse_github(self):
        p = repo_access.parse_github
        self.assertEqual(p("https://github.com/octo/demo"), ("octo", "demo"))
        self.assertEqual(p("https://github.com/octo/demo.git/"), ("octo", "demo"))
        self.assertEqual(p("git@github.com:octo/demo.git"), ("octo", "demo"))
        self.assertIsNone(p("https://gitlab.com/octo/demo"))
        self.assertIsNone(p("https://github.com/octo"))


class CloneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ui"))
        self.src = make_bare_repo(self.tmp)
        self.dest = self.tmp / "repos"
        # the UI only accepts http(s)/ssh links; the tests clone from a local path instead
        p = mock.patch.object(repo_access, "validate_url", side_effect=lambda u: u)
        p.start()
        self.addCleanup(p.stop)
        e = mock.patch.dict(os.environ, NO_TOKEN_ENV)
        e.start()
        self.addCleanup(e.stop)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_clone_then_reuse(self):
        r = repo_access.clone(str(self.src), self.dest)
        self.assertTrue((r.path / "a.txt").is_file())
        self.assertFalse(r.reused)
        again = repo_access.clone(str(self.src), self.dest)
        self.assertEqual(again.path, r.path)
        self.assertTrue(again.reused)

    def test_other_repo_with_same_name_gets_its_own_folder(self):
        r1 = repo_access.clone(str(self.src), self.dest)
        other = self.tmp / "other" / "src"
        other.parent.mkdir()
        shutil.copytree(self.src, other)
        r2 = repo_access.clone(str(other), self.dest)
        self.assertNotEqual(r1.path, r2.path)

    def test_missing_repo_is_a_plain_error(self):
        with self.assertRaises(RepoError):
            repo_access.clone(str(self.tmp / "nope"), self.dest)

    def test_auth_wall_asks_for_credentials_then_sends_token_without_leaking_it(self):
        srv = FakeServer(lambda h: reply(h, 401, b"no", {"WWW-Authenticate": 'Basic realm="x"'}))
        self.addCleanup(srv.close)
        url = srv.url + "/o/r.git"
        with self.assertRaises(NeedsCredentials):
            repo_access.clone(url, self.dest)
        with self.assertRaises(NeedsCredentials) as cm:
            repo_access.clone(url, self.dest, Credentials("s3cret-token"))
        self.assertNotIn("s3cret-token", str(cm.exception))
        sent = [h.get("Authorization", "") for _, _, h in srv.requests]
        self.assertTrue(any(a.startswith("Basic ") for a in sent), "the token should reach git as a header")
        self.assertFalse(any((self.dest / n).exists() for n in os.listdir(self.dest)) if self.dest.exists() else False)

    def test_environment_token_is_tried_before_asking(self):
        srv = FakeServer(lambda h: reply(h, 401, b"no", {"WWW-Authenticate": 'Basic realm="x"'}))
        self.addCleanup(srv.close)
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "from-env"}):
            with self.assertRaises(NeedsCredentials) as cm:
                repo_access.clone(srv.url + "/o/r.git", self.dest)
        self.assertIn("not accepted", str(cm.exception))
        self.assertNotIn("from-env", str(cm.exception))


class ForkTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="uf"))
        self.src = make_bare_repo(self.tmp)
        self.dest = self.tmp / "repos"
        e = mock.patch.dict(os.environ, NO_TOKEN_ENV)
        e.start()
        self.addCleanup(e.stop)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def github(self, fork_status=202, ready_after=1):
        state = {"gets": 0}

        def handler(h):
            if h.command == "POST" and h.path == "/repos/octo/demo/forks":
                body = json.dumps({"full_name": "me/demo", "clone_url": str(self.src)}).encode()
                return reply(h, fork_status, body if fork_status < 300 else b'{"message":"nope"}')
            if h.command == "GET" and h.path == "/repos/me/demo":
                state["gets"] += 1
                return reply(h, 200 if state["gets"] > ready_after else 404, b"{}")
            reply(h, 404, b"{}")

        srv = FakeServer(handler)
        self.addCleanup(srv.close)
        return srv

    def test_fork_creates_fork_waits_for_it_and_clones(self):
        gh = self.github()
        r = repo_access.fork("https://github.com/octo/demo", self.dest, Credentials("tok"), api_base=gh.url,
                             sleep=lambda s: None)
        self.assertEqual(r.fork_name, "me/demo")
        self.assertTrue((r.path / "a.txt").is_file())
        self.assertIn("Forked to me/demo", r.describe())
        self.assertEqual(gh.requests[0][2].get("Authorization"), "Bearer tok")
        code = subprocess.run(["git", "remote", "get-url", "upstream"], cwd=r.path, capture_output=True, text=True)
        self.assertEqual(code.stdout.strip(), "https://github.com/octo/demo")
        self.assertGreaterEqual(len([q for q in gh.requests if q[0] == "GET"]), 2)  # polled until ready

    def test_fork_without_token_asks_for_one(self):
        with self.assertRaises(NeedsCredentials):
            repo_access.fork("https://github.com/octo/demo", self.dest, None, api_base="http://127.0.0.1:1")

    def test_fork_with_environment_token(self):
        gh = self.github()
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "env-tok"}):
            repo_access.fork("https://github.com/octo/demo", self.dest, None, api_base=gh.url, sleep=lambda s: None)
        self.assertEqual(gh.requests[0][2].get("Authorization"), "Bearer env-tok")

    def test_rejected_token_asks_again(self):
        gh = self.github(fork_status=401)
        with self.assertRaises(NeedsCredentials):
            repo_access.fork("https://github.com/octo/demo", self.dest, Credentials("bad"), api_base=gh.url)

    def test_fork_is_github_only(self):
        with self.assertRaises(RepoError):
            repo_access.fork("https://gitlab.com/octo/demo", self.dest, Credentials("t"))


# ------------------------------------------------------------------ workflow + HTTP
def spec(**over):
    base = {"questions": [], "summary": "percentage()", "in_scope": [], "out_of_scope": [], "assumptions": [],
            "acceptance": ["percentage(1, 4) == 25.0", "percentage(5, 0) raises ValueError"]}
    base.update(over)
    return {"tool": "finish", "args": {"result": base}}


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="uw"))
        script = json.loads((ROOT / "examples" / "scripted.json").read_text(encoding="utf-8"))
        script["manager"] = [spec(questions=["Round to how many decimals?"], acceptance=[]), spec(summary="v1")]
        (self.tmp / "s.json").write_text(json.dumps(script), encoding="utf-8")
        (self.tmp / "factory.toml").write_text(
            '[run]\nstatus_interval_sec = 1\nllm_backoff_sec = 0\n[models.scripted]\nprovider = "scripted"\n'
            'script = "s.json"\n[roles]\nmanager=["scripted"]\narchitect=["scripted"]\ntester=["scripted"]\n'
            'builder=["scripted"]\nreviewer=["scripted"]\n', encoding="utf-8")
        self.wf = Workflow(self.tmp / "factory.toml", self.tmp / "runs", self.tmp / "repos")
        self.srv = make_server(self.wf, 0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.port = self.srv.server_address[1]

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def call(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        h = {"Content-Type": "application/json", **(headers or {})}
        c.request(method, path, json.dumps(body) if body is not None else None, h)
        r = c.getresponse()
        data = r.read()
        c.close()
        try:
            return r.status, json.loads(data)
        except ValueError:
            return r.status, data

    def wait_for(self, pred, what, timeout=120):
        end = time.time() + timeout
        while time.time() < end:
            _, s = self.call("GET", "/api/state")
            if pred(s):
                return s
            time.sleep(0.2)
        self.fail(f"timed out waiting for {what}: {s}")

    def use_toy_repo(self):
        from factory.repo_access import RepoResult
        self.wf.repo = RepoResult(ROOT / "examples" / "toy-repo", "https://github.com/o/toy", "clone")
        self.wf.stage = "need_problem"

    def test_page_is_served(self):
        code, body = self.call("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(b"Software Factory", body)

    def test_full_run_with_question_and_approval(self):
        self.use_toy_repo()
        code, s = self.call("POST", "/api/start", {"problem": "Add percentage(part, whole) to calc.py"})
        self.assertEqual(code, 200, s)
        q = self.wait_for(lambda s: s["pending"], "the Manager's question")["pending"]
        self.assertEqual(q["kind"], "question")
        self.assertEqual(q["text"], "Round to how many decimals?")
        self.assertEqual(self.call("POST", "/api/answer", {"id": q["id"], "text": "2"})[0], 200)
        a = self.wait_for(lambda s: s["pending"] and s["pending"]["id"] != q["id"], "the spec for approval")["pending"]
        self.assertEqual(a["kind"], "approve")
        self.assertIn("percentage", a["text"])
        code, err = self.call("POST", "/api/answer", {"id": a["id"], "text": ""})  # empty is not an approval
        self.assertEqual(code, 400)
        self.assertEqual(self.call("POST", "/api/answer", {"id": a["id"], "text": "y"})[0], 200)
        done = self.wait_for(lambda s: s["stage"] == "finished", "the run to finish", timeout=240)
        self.assertEqual(done["result"]["outcome"], "complete", done)
        self.assertEqual([p["status"] for p in done["run"]["phases"]], ["done"] * 4 + ["skipped"])  # deploy is off by default
        self.assertTrue(Path(done["result"]["workspace"]).is_dir())
        self.assertIn("Factory run", done["result"]["report"])
        self.assertEqual(self.call("POST", "/api/reset", {})[0], 200)
        self.assertEqual(self.wf.snapshot()["stage"], "need_repo")

    def test_skip_questions_runs_without_asking(self):
        self.use_toy_repo()
        self.call("POST", "/api/start", {"problem": "Add percentage(part, whole) to calc.py", "skip_questions": True})
        done = self.wait_for(lambda s: s["stage"] == "finished" or s["pending"], "finish or a question", timeout=240)
        self.assertIsNone(done["pending"])
        self.assertEqual(done["stage"], "finished")

    def test_cannot_start_before_a_repo_or_with_a_short_problem(self):
        code, s = self.call("POST", "/api/start", {"problem": "Add percentage to calc.py"})
        self.assertEqual(code, 400)
        self.use_toy_repo()
        code, s = self.call("POST", "/api/start", {"problem": "fix"})
        self.assertEqual(code, 400)

    def test_bad_repo_link_is_reported(self):
        code, s = self.call("POST", "/api/repo", {"url": "--upload-pack=x", "action": "clone"})
        self.assertEqual(code, 200)
        self.assertEqual(s["stage"], "need_repo")
        self.assertIn("link", s["error"].lower())

    def test_credentials_are_requested_and_never_echoed(self):
        fake = FakeServer(lambda h: reply(h, 401, b"no", {"WWW-Authenticate": 'Basic realm="x"'}))
        self.addCleanup(fake.close)
        with mock.patch.dict(os.environ, NO_TOKEN_ENV):
            self.call("POST", "/api/repo", {"url": fake.url + "/o/r.git", "action": "clone"})
            s = self.wait_for(lambda s: s["stage"] != "getting_repo", "the clone attempt")
            self.assertEqual(s["stage"], "need_credentials")
            self.call("POST", "/api/repo", {"url": fake.url + "/o/r.git", "action": "clone", "token": "tok-123456"})
            s = self.wait_for(lambda s: s["stage"] != "getting_repo", "the retry")
        self.assertEqual(s["stage"], "need_credentials")
        self.assertNotIn("tok-123456", json.dumps(s))

    def test_fork_asks_for_a_token_up_front(self):
        with mock.patch.dict(os.environ, NO_TOKEN_ENV):
            self.call("POST", "/api/repo", {"url": "https://github.com/octo/demo", "action": "fork"})
            s = self.wait_for(lambda s: s["stage"] != "getting_repo", "the fork attempt")
        self.assertEqual(s["stage"], "need_credentials")
        self.assertEqual(s["cred_host"], "github.com")
        self.assertTrue(s["token_url"])

    def test_missing_model_key_blocks_the_start_until_given(self):
        (self.tmp / "factory.toml").write_text(
            '[models.m]\nprovider="openai_compat"\nbase_url="http://127.0.0.1:1"\napi_key_env="UI_TEST_KEY_XYZ"\nmodel="x"\n',
            encoding="utf-8")
        self.use_toy_repo()
        os.environ.pop("UI_TEST_KEY_XYZ", None)
        self.addCleanup(os.environ.pop, "UI_TEST_KEY_XYZ", None)
        self.assertEqual(self.wf.snapshot()["missing_keys"], ["UI_TEST_KEY_XYZ"])
        self.assertEqual(self.call("POST", "/api/start", {"problem": "Add percentage to calc.py"})[0], 400)
        self.assertEqual(self.call("POST", "/api/model-key", {"name": "PATH", "value": "x"})[0], 400)  # only needed keys
        self.assertEqual(self.call("POST", "/api/model-key", {"name": "UI_TEST_KEY_XYZ", "value": "k"})[0], 200)
        self.assertEqual(self.wf.snapshot()["missing_keys"], [])

    def test_only_local_json_requests_are_accepted(self):
        self.assertEqual(self.call("GET", "/api/state", headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(self.call("POST", "/api/reset", {}, headers={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.call("POST", "/api/reset", {}, headers={"Content-Type": "text/plain"})[0], 415)


if __name__ == "__main__":
    unittest.main()
