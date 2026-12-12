"""Tests for the factory itself. Run: python -m unittest discover -s tests -v   (from software-factory/)"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from factory import config as config_mod, gitops, intake                      # noqa: E402
from factory.agent import fenced_content, parse_action                        # noqa: E402
from factory.config import Config                                             # noqa: E402
from factory.pipeline import Pipeline                                         # noqa: E402
from factory.runlog import RunLog                                             # noqa: E402
from factory.skills import Skills                                             # noqa: E402
from factory.stations import Checker                                          # noqa: E402
from factory.tools import Tools                                               # noqa: E402


def make_cfg():
    return Config({"models": {"m": {"provider": "scripted", "script": "x.json"}}}, ROOT)


class ParseActionTests(unittest.TestCase):
    def test_plain_json(self):
        self.assertEqual(parse_action('{"tool":"read_file","args":{"path":"a.py"}}'),
                         {"tool": "read_file", "args": {"path": "a.py"}})

    def test_prose_and_fence_around_json(self):
        text = 'Sure, let me look.\n```json\n{"tool": "list_dir", "args": {"path": "."}}\n```'
        self.assertEqual(parse_action(text)["tool"], "list_dir")

    def test_aliases_and_flat_args(self):
        a = parse_action('{"action": "grep", "pattern": "foo", "path": "src"}')
        self.assertEqual(a, {"tool": "grep", "args": {"pattern": "foo", "path": "src"}})

    def test_no_action(self):
        self.assertIsNone(parse_action("I think we should refactor."))

    def test_fenced_content_skips_action_block(self):
        text = '{"tool":"write_file","args":{"path":"a.py"}}\n```python\nprint(1)\n```'
        self.assertEqual(fenced_content(text), "print(1)\n")


class ToolsTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="ft"))
        (self.d / "a.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
        self.cfg = make_cfg()

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def builder(self):
        return Tools(self.d, "builder", self.cfg, Skills(), can_write=True,
                     deny_write=(intake.VISIBLE_DIR, intake.HIDDEN_DIR), can_run=True)

    def test_path_escape_blocked(self):
        self.assertIn("escapes", self.builder().call("read_file", {"path": "../secret.txt"}))

    def test_git_dir_blocked(self):
        self.assertIn("off limits", self.builder().call("read_file", {"path": ".git/config"}))

    def test_builder_cannot_edit_factory_tests(self):
        out = self.builder().call("write_file", {"path": "tests/factory_visible/t.py", "content": "x"})
        self.assertIn("protected", out)
        self.assertFalse((self.d / "tests").exists())

    def test_tester_confined_to_factory_dirs(self):
        t = Tools(self.d, "tester", self.cfg, Skills(), can_write=True,
                  write_prefixes=[intake.VISIBLE_DIR, intake.HIDDEN_DIR])
        self.assertIn("only write under", t.call("write_file", {"path": "calc.py", "content": "x"}))
        self.assertIn("wrote", t.call("write_file", {"path": "tests/factory_hidden/t.py", "content": "x"}))

    def test_reviewer_is_read_only(self):
        r = Tools(self.d, "reviewer", self.cfg, Skills())
        self.assertIn("cannot write", r.call("write_file", {"path": "a.py", "content": "x"}))
        self.assertIn("cannot run", r.call("run", {"cmd": "echo hi"}))

    def test_replace_requires_unique_match(self):
        b = self.builder()
        self.assertIn("matches", b.call("replace_in_file", {"path": "a.py", "old": "= ", "new": ":="}))
        self.assertIn("edited", b.call("replace_in_file", {"path": "a.py", "old": "x = 1", "new": "x = 5"}))

    def test_dangerous_commands_denied(self):
        self.assertIn("not allowed", self.builder().call("run", {"cmd": "git push origin main"}))

    def test_unknown_tool_and_bad_args(self):
        self.assertIn("unknown tool", self.builder().call("delete_everything", {}))
        self.assertIn("bad arguments", self.builder().call("read_file", {"nope": 1}))


class CountTests(unittest.TestCase):
    def test_unittest(self):
        self.assertEqual(intake.parse_counts("Ran 6 tests in 0.1s\n\nFAILED (failures=2)"), (4, 6))
        self.assertEqual(intake.parse_counts("Ran 3 tests in 0.1s\n\nOK"), (3, 3))

    def test_pytest(self):
        self.assertEqual(intake.parse_counts("===== 2 failed, 5 passed in 0.31s ====="), (5, 7))

    def test_node(self):
        self.assertEqual(intake.parse_counts("# tests 4\n# pass 3\n# fail 1\n"), (3, 4))

    def test_jest(self):
        self.assertEqual(intake.parse_counts("Tests:       1 failed, 4 passed, 5 total"), (4, 5))

    def test_unknown(self):
        self.assertIsNone(intake.parse_counts("hello"))

    def test_failed_names(self):
        out = "FAIL: test_zero_whole (test_x.TestEdges.test_zero_whole)\nFAILED tests/a.py::test_b - boom"
        self.assertEqual(len(intake.failed_names(out)), 2)


class CheckerTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="fc"))
        gitops.git(["init", "--quiet"], self.d)
        (self.d / "seed.txt").write_text("x", encoding="utf-8")
        gitops.commit_all(self.d, "base")
        rules = Checker.load_rules(ROOT / "rules.toml", self.d)
        self.chk = Checker(self.d, {"test_cmd": None}, make_cfg(), rules, self.d / "_stash", RunLog(self.d / "_log"))

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_secret_detected_and_masked(self):
        fake = "AKIA" + "ABCDEFGHIJKLMNOP"
        (self.d / "conf.py").write_text(f'KEY = "{fake}"\n', encoding="utf-8")
        r = self.chk.secret_scan()
        self.assertFalse(r.ok)
        self.assertNotIn(fake, r.details)

    def test_placeholder_is_not_a_secret(self):
        (self.d / "conf.py").write_text('api_key = os.environ["API_KEY"]\npassword = "<your-password>"\n', encoding="utf-8")
        self.assertTrue(self.chk.secret_scan().ok)

    def test_env_file_blocked_but_example_allowed(self):
        (self.d / ".env").write_text("A=1\n", encoding="utf-8")
        self.assertFalse(self.chk.rules_check().ok)
        (self.d / ".env").unlink()
        (self.d / ".env.example").write_text("A=\n", encoding="utf-8")
        self.assertTrue(self.chk.rules_check().ok)

    def test_source_change_without_any_tests_blocked(self):
        (self.d / "app.py").write_text("print(1)\n", encoding="utf-8")
        r = self.chk.rules_check()
        self.assertFalse(r.ok)
        self.assertIn("change-has-tests", r.details)

    def test_implicit_flow_blocked(self):
        (self.d / "tests").mkdir()
        (self.d / "tests" / "test_a.py").write_text("pass\n", encoding="utf-8")
        (self.d / "login.js").write_text("const u = '?response_type=token';\n", encoding="utf-8")
        self.assertFalse(self.chk.rules_check().ok)


class SkillTests(unittest.TestCase):
    def test_factory_skills_load_with_descriptions(self):
        s = Skills.load(ROOT / "skills")
        self.assertIn("potato-login", s.names())
        self.assertIn("sunset-ui", s.names())
        self.assertTrue(s.get("potato-login")["description"])


class EndToEndTests(unittest.TestCase):
    """Full line with the scripted model: attempt 1 is buggy and must be caught, attempt 2 passes."""

    def test_dry_run(self):
        runs = Path(tempfile.mkdtemp(prefix="fr"))
        try:
            cfg = config_mod.load(ROOT / "examples" / "mock.toml")
            problem = (ROOT / "examples" / "toy-problem.md").read_text(encoding="utf-8")
            pipe = Pipeline(cfg, str(ROOT / "examples" / "toy-repo"), problem, runs / "r1", ROOT)
            s = pipe.run()
            self.assertEqual(s["outcome"], "complete", s)
            self.assertEqual(s["tasks"][0]["attempts"], 2)
            self.assertEqual(s["tests"], {"passing": 6, "total": 6})
            ws = Path(s["workspace"])
            log = gitops.log_oneline(ws)
            self.assertIn("hidden acceptance tests", log)
            # the hidden tests must not exist in any commit before the final one
            _, tree = gitops.git(["ls-tree", "-r", "--name-only", "HEAD~1"], ws)
            self.assertNotIn("factory_hidden", tree)
            # failure feedback to the builder never carried hidden test source
            events = [json.loads(x) for x in (runs / "r1" / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            fb = [e["feedback_sent"] for e in events if e["kind"] == "attempt_failed"]
            self.assertTrue(fb)
            self.assertNotIn("assertRaises", " ".join(fb))
            self.assertTrue((runs / "r1" / "status.md").read_text(encoding="utf-8").startswith("# status"))
        finally:
            shutil.rmtree(runs, ignore_errors=True)


def scripted_run(edit=None, run=None, requirements=None, deploy=None, ask=None):
    """Run the whole line with a copy of examples/scripted.json, edited per test. Returns (summary, run_dir)."""
    tmp = Path(tempfile.mkdtemp(prefix="fp"))
    script = json.loads((ROOT / "examples" / "scripted.json").read_text(encoding="utf-8"))
    if edit:
        edit(script)
    (tmp / "s.json").write_text(json.dumps(script), encoding="utf-8")
    cfg = Config({"run": {"status_interval_sec": 1, "llm_backoff_sec": 0, **(run or {})},
                  "requirements": {"mode": "interactive" if ask else "auto", **(requirements or {})},
                  "deploy": deploy or {},
                  "models": {"scripted": {"provider": "scripted", "script": "s.json", "price_in": 0.5, "price_out": 1.5}}},
                 tmp)
    problem = (ROOT / "examples" / "toy-problem.md").read_text(encoding="utf-8")
    pipe = Pipeline(cfg, str(ROOT / "examples" / "toy-repo"), problem, tmp / "run", ROOT, ask=ask,
                    say=lambda *a, **k: None)
    return pipe.run(), tmp / "run", tmp


def answers(*replies):
    it = iter(replies)
    return lambda prompt="": next(it)


def spec(**over):
    base = {"questions": [], "summary": "percentage()", "in_scope": [], "out_of_scope": [], "assumptions": [],
            "acceptance": ["percentage(1, 4) == 25.0", "percentage(5, 0) raises ValueError"]}
    base.update(over)
    return {"tool": "finish", "args": {"result": base}}


class PhaseTests(unittest.TestCase):
    """The five phases: requirements with a person, design with dependencies, deploy, and the log fields."""

    def tearDown(self):
        shutil.rmtree(getattr(self, "tmp", ""), ignore_errors=True)

    def events(self, run_dir):
        return [json.loads(x) for x in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]

    def test_interactive_questions_change_request_and_approval(self):
        def edit(sc):
            sc["manager"] = [spec(questions=["Round to how many decimals?", "What if whole is 0?"], acceptance=[]),
                             spec(summary="v1"),
                             spec(summary="v2", assumptions=["negative inputs are allowed"])]
        s, run, self.tmp = scripted_run(edit, ask=answers("2 decimals", "", "Say that negative inputs are allowed", "y"))
        self.assertEqual(s["outcome"], "complete", s)
        self.assertEqual([p["phase"] for p in s["phases"]], ["requirements", "design", "develop", "test", "deploy"])
        conv = (run / "conversation.md").read_text(encoding="utf-8")
        self.assertIn("Round to how many decimals?", conv)
        self.assertIn("use your best assumption", conv)          # the empty answer
        self.assertIn("CHANGE REQUEST", conv)
        saved = json.loads((run / "spec.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["summary"], "v2")                   # the approved version is the one kept
        self.assertIn("negative inputs are allowed", (run / "requirements.md").read_text(encoding="utf-8"))
        self.assertEqual(len([e for e in self.events(run) if e["kind"] == "spec_approved"]), 1)

    def test_spec_never_approved_stops_before_design(self):
        def edit(sc):
            sc["manager"] = [spec() for _ in range(4)]
        s, run, self.tmp = scripted_run(edit, ask=answers("no", "no", "no", "no"))
        self.assertTrue(s["outcome"].startswith("stopped: the person did not approve"), s["outcome"])
        self.assertEqual([p["phase"] for p in s["phases"]], ["requirements"])
        self.assertFalse((run / "plan.json").exists())

    def test_task_depending_on_a_stuck_task_is_skipped(self):
        def edit(sc):
            sc["architect"] = [{"tool": "finish", "args": {"result": {"summary": "two steps", "approach": "",
                "tasks": [{"title": "first"}, {"title": "second", "depends_on": [1]}]}}}]
            sc["tester"] = [{"tool": "finish", "args": {"result": "no tests"}}]
            sc["builder"] = [{"tool": "write_file", "args": {"path": ".env", "content": "A=1\n"}},  # blocked by rules
                             {"tool": "finish", "args": {"result": "done"}},
                             {"tool": "finish", "args": {"result": "done"}},
                             {"tool": "finish", "args": {"result": "done"}}]
        s, run, self.tmp = scripted_run(edit, run={"max_final_fix_rounds": 0})
        self.assertEqual(s["outcome"], "partial")
        self.assertEqual([t["status"] for t in s["tasks"]], ["stuck", "skipped"])
        self.assertEqual(s["tasks"][1]["attempts"], 0)
        builder_sessions = [e for e in self.events(run) if e["kind"] == "agent_done" and e["role"] == "builder"]
        self.assertEqual(len(builder_sessions), 3)                # no tokens spent on the skipped task

    def test_deploy_runs_after_tests_pass(self):
        cmd = f'"{sys.executable}" -c "open(\'deployed.txt\', \'w\').write(\'ok\')"'
        s, run, self.tmp = scripted_run(deploy={"enabled": True, "command": cmd})
        self.assertEqual(s["outcome"], "complete", s)
        self.assertEqual(s["deploy"]["status"], "deployed")
        self.assertTrue((Path(s["workspace"]) / "deployed.txt").exists())
        self.assertIn("exit code 0", (run / "deploy.log").read_text(encoding="utf-8"))

    def test_failed_deploy_makes_the_run_partial(self):
        cmd = f'"{sys.executable}" -c "raise SystemExit(3)"'
        s, run, self.tmp = scripted_run(deploy={"enabled": True, "command": cmd})
        self.assertEqual(s["deploy"]["status"], "failed")
        self.assertEqual(s["outcome"], "partial")

    def test_every_model_call_logs_phase_model_and_price(self):
        s, run, self.tmp = scripted_run()
        calls = [e for e in self.events(run) if e["kind"] == "llm_call"]
        self.assertTrue(calls)
        for e in calls:
            for k in ("phase", "role", "model", "provider", "tokens_in", "tokens_out",
                      "price_in_per_m", "price_out_per_m", "cost"):
                self.assertIn(k, e)
        self.assertEqual({e["phase"] for e in calls}, {"requirements", "design", "develop"})
        self.assertEqual(calls[0]["price_in_per_m"], 0.5)
        self.assertGreater(s["usage"]["cost_usd"], 0)
        self.assertIn("price_in_per_m", s["usage"]["by_model"]["scripted"])
        report = (run / "report.md").read_text(encoding="utf-8")
        self.assertIn("## Phases", report)
        self.assertIn("| requirements |", report)


class InferToolTests(unittest.TestCase):
    """Bare argument objects (no tool name) map to the tool their argument names imply."""

    def test_inference(self):
        from factory.agent import parse_action
        cases = {'{"path": "calc.py", "line_start": 1, "line_end": 40}': "read_file",
                 '{"path": "calc.py"}': "read_file", '{"path": "."}': "list_dir", '{"path": "src"}': "list_dir",
                 '{"pattern": "def add"}': "grep", '{"cmd": "pytest -q"}': "run",
                 '{"path": "a.py", "content": "x"}': "write_file", '{"path": "a.py", "old": "a", "new": "b"}': "replace_in_file",
                 '{"name": "potato-login"}': "load_skill", '{"result": "done"}': "finish"}
        for text, tool in cases.items():
            self.assertEqual(parse_action("thinking... " + text)["tool"], tool, text)
        act = parse_action('{"summary": "s", "tasks": [{"title": "t"}]}')        # result without the wrapper
        self.assertEqual((act["tool"], act["args"]["result"]["summary"]), ("finish", "s"))
        self.assertEqual(parse_action('{"tool": "list_dir", "args": {"path": "."}}'),
                         {"tool": "list_dir", "args": {"path": "."}})            # normal replies are unchanged
        self.assertIsNone(parse_action("no json here"))

    def test_line_start_alias_reads_the_file(self):
        tmp = Path(tempfile.mkdtemp(prefix="fa"))
        try:
            (tmp / "calc.py").write_text("one\ntwo\nthree\n", encoding="utf-8")
            cfg = config_mod.load(ROOT / "examples" / "mock.toml")
            out = Tools(tmp, "architect", cfg, Skills()).call("read_file", {"path": "calc.py", "line_start": 2, "line_end": 2})
            self.assertIn("two", out)
            self.assertNotIn("ERROR", out)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class HttpClientTests(unittest.TestCase):
    """The OpenAI-compatible client against a fake local server: 429 retry, fallback, think-stripping, usage."""

    def setUp(self):
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        outer = self
        outer.hits = {"primary": 0, "backup": 0}
        outer.auth = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n))
                outer.auth.append(self.headers.get("Authorization"))
                which = "primary" if body["model"] == "p" else "backup"
                outer.hits[which] += 1
                if which == "primary" and outer.hits["primary"] == 1:
                    self.send_response(429); self.end_headers(); self.wfile.write(b'{"error":"slow down"}'); return
                if which == "primary" and body["messages"][-1]["content"] == "die":
                    self.send_response(400); self.end_headers(); self.wfile.write(b'{"error":"context too long"}'); return
                out = {"choices": [{"message": {"content": "<think>hmm</think>" + '{"tool":"finish","args":{"result":"ok"}}'}}],
                       "usage": {"prompt_tokens": 11, "completion_tokens": 7}}
                data = json.dumps(out).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
                self.wfile.write(data)

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{self.srv.server_port}/v1"
        self.cfg = Config({
            "run": {"llm_backoff_sec": 0},
            "models": {"p": {"provider": "openai_compat", "base_url": base, "model": "p", "price_in": 1.0, "price_out": 2.0,
                             "api_key": "k"},
                       "b": {"provider": "openai_compat", "base_url": base, "model": "b"}},
            "roles": {"builder": ["p", "b"]}}, ROOT)
        self.tmp = Path(tempfile.mkdtemp(prefix="fh"))
        self.log = RunLog(self.tmp)

    def tearDown(self):
        self.srv.shutdown()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_retry_strip_think_usage_and_cost(self):
        from factory.llm import LLM
        text = LLM(self.cfg, self.log).chat("builder", [{"role": "user", "content": "hi"}])
        self.assertEqual(text, '{"tool":"finish","args":{"result":"ok"}}')
        self.assertEqual(self.hits["primary"], 2)             # 429 once, then success
        self.assertEqual((self.log.tokens_in, self.log.tokens_out), (11, 7))
        self.assertAlmostEqual(self.log.cost, (11 * 1.0 + 7 * 2.0) / 1e6)
        self.assertEqual(self.auth[0], "Bearer k")

    def test_fatal_error_falls_back_to_next_model(self):
        from factory.llm import LLM
        llm = LLM(self.cfg, self.log)
        llm.chat("builder", [{"role": "user", "content": "warm up"}])   # consumes the 429
        text = llm.chat("builder", [{"role": "user", "content": "die"}])
        self.assertIn("finish", text)
        self.assertEqual(self.hits["backup"], 1)


class DatabricksTests(unittest.TestCase):
    """provider = "databricks": gateway / serving URLs, service-principal OAuth, personal tokens, .env and local file."""

    ENV = ("DATABRICKS_TOKEN", "DATABRICKS_HOST", "DATABRICKS_CLIENT_ID", "DATABRICKS_CLIENT_SECRET", "DATABRICKS_GATEWAY_URL")

    def setUp(self):
        import base64
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        outer = self
        outer.seen, outer.token_requests, outer.reject_next = [], [], 0
        outer.bodies, outer.think_until = [], 0   # think_until: replies are cut off (no text) below this max_tokens
        outer.tool_call = None                    # if set: reply with empty content and this native tool call
        outer.reasoning_only = None               # if set: reply with empty content and this reasoning_content

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, code, obj):
                data = json.dumps(obj).encode()
                self.send_response(code); self.send_header("Content-Type", "application/json"); self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                if self.path == "/oidc/v1/token":
                    basic = base64.b64decode(self.headers["Authorization"].split()[1]).decode()
                    outer.token_requests.append((basic, raw.decode()))
                    if basic != "sp-id:sp-secret":
                        return self.reply(401, {"error": "invalid_client"})
                    return self.reply(200, {"access_token": f"oauth-{len(outer.token_requests)}", "expires_in": 3600})
                body = json.loads(raw)
                outer.bodies.append(body)
                outer.seen.append((self.path, self.headers.get("Authorization"), body["model"]))
                if outer.reasoning_only is not None:
                    return self.reply(200, {"choices": [{"finish_reason": "stop", "message": {
                        "role": "assistant", "content": "", "reasoning_content": outer.reasoning_only}}],
                        "usage": {"prompt_tokens": 5, "completion_tokens": 55}})
                if outer.tool_call:
                    return self.reply(200, {"choices": [{"finish_reason": "stop", "message": {
                        "role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function",
                        "function": outer.tool_call}]}}], "usage": {"prompt_tokens": 5, "completion_tokens": 50}})
                if body.get("max_tokens", 0) < outer.think_until:
                    return self.reply(200, {"choices": [{"finish_reason": "length", "message": {"content": [
                        {"type": "reasoning", "summary": [{"type": "summary_text", "text": "thinking..."}]}]}}],
                        "usage": {"prompt_tokens": 5, "completion_tokens": body["max_tokens"]}})
                if outer.reject_next:
                    outer.reject_next -= 1
                    return self.reply(401, {"error": "token expired"})
                parts = [{"type": "reasoning", "summary": []}, {"type": "text", "text": '{"tool":"list_dir","args":{"path":"."}}'}]
                self.reply(200, {"choices": [{"message": {"content": parts}}], "usage": {"prompt_tokens": 5, "completion_tokens": 3}})

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        self.tmp = Path(tempfile.mkdtemp(prefix="fd"))
        self._env = {k: os.environ.pop(k) for k in self.ENV if k in os.environ}

    def tearDown(self):
        self.srv.shutdown()
        shutil.rmtree(self.tmp, ignore_errors=True)
        for k in self.ENV:
            os.environ.pop(k, None)
        os.environ.update(self._env)

    def llm(self, databricks, model_extra=None, models=None):
        from factory.llm import LLM
        cfg = Config({"run": {"llm_backoff_sec": 0, "llm_retries": 0}, "databricks": databricks,
                      "models": models or {"d": {"provider": "databricks", "model": "my-model", **(model_extra or {})}},
                      "roles": {"builder": list((models or {"d": 0}).keys())}}, ROOT)
        return LLM(cfg, RunLog(self.tmp))

    def hi(self, llm):
        return llm.chat("builder", [{"role": "user", "content": "hi"}])

    def test_gateway_is_default_and_oauth_service_principal(self):
        os.environ.update(DATABRICKS_HOST=self.url, DATABRICKS_CLIENT_ID="sp-id", DATABRICKS_CLIENT_SECRET="sp-secret")
        llm = self.llm({})
        self.assertEqual(self.hi(llm), '{"tool":"list_dir","args":{"path":"."}}')   # text part kept, reasoning dropped
        self.hi(llm)
        self.assertEqual(self.seen[0], ("/ai-gateway/mlflow/v1/chat/completions", "Bearer oauth-1", "my-model"))
        self.assertEqual(len(self.token_requests), 1)                              # cached for the second call
        self.assertIn("grant_type=client_credentials", self.token_requests[0][1])
        self.assertIn("scope=all-apis", self.token_requests[0][1])

    def test_reasoning_model_cut_off_gets_more_room_and_extra_body_is_sent(self):
        os.environ.update(DATABRICKS_HOST=self.url, DATABRICKS_CLIENT_ID="sp-id", DATABRICKS_CLIENT_SECRET="sp-secret")
        self.think_until = 6000
        llm = self.llm({}, {"max_tokens": 4096, "extra_body": {"reasoning_effort": "low"}})
        self.assertIn("list_dir", self.hi(llm))
        self.assertEqual([b["max_tokens"] for b in self.bodies], [4096, 8192])   # cut off once, then doubled
        self.assertEqual(self.bodies[0]["reasoning_effort"], "low")

    def test_native_tool_call_is_translated_into_a_factory_action(self):
        from factory.agent import parse_action
        os.environ.update(DATABRICKS_HOST=self.url, DATABRICKS_CLIENT_ID="sp-id", DATABRICKS_CLIENT_SECRET="sp-secret")
        self.tool_call = {"name": "list_dir", "arguments": '{"path": "src"}'}
        self.assertEqual(parse_action(self.hi(self.llm({}))), {"tool": "list_dir", "args": {"path": "src"}})
        self.tool_call = {"name": "functions.finish", "arguments": '{"args": {"result": {"summary": "x"}}}'}
        self.assertEqual(parse_action(self.hi(self.llm({}))), {"tool": "finish", "args": {"result": {"summary": "x"}}})

    def test_request_written_inside_reasoning_content_is_used(self):
        from factory.agent import parse_action
        os.environ.update(DATABRICKS_HOST=self.url, DATABRICKS_CLIENT_ID="sp-id", DATABRICKS_CLIENT_SECRET="sp-secret")
        self.reasoning_only = 'I should look at the repo first. {"tool": "list_dir", "args": {"path": "."}}'
        self.assertEqual(parse_action(self.hi(self.llm({}))), {"tool": "list_dir", "args": {"path": "."}})

    def test_bare_arguments_in_reasoning_become_the_right_tool(self):
        from factory.agent import parse_action
        os.environ.update(DATABRICKS_HOST=self.url, DATABRICKS_CLIENT_ID="sp-id", DATABRICKS_CLIENT_SECRET="sp-secret")
        self.reasoning_only = ("We need to design tasks to add function to calc.py. Let's inspect calc.py."
                               '{"path":"calc.py","line_start":1,"line_end":400}\n')
        act = parse_action(self.hi(self.llm({})))
        self.assertEqual((act["tool"], act["args"]["path"]), ("read_file", "calc.py"))

    def test_reasoning_without_a_request_is_shown_in_the_error(self):
        from factory.llm import LLMError
        os.environ.update(DATABRICKS_HOST=self.url, DATABRICKS_CLIENT_ID="sp-id", DATABRICKS_CLIENT_SECRET="sp-secret")
        self.reasoning_only = "We need to plan the percentage function."
        with self.assertRaises(LLMError) as ctx:
            self.hi(self.llm({}))
        self.assertIn("reasoning starts: 'We need to plan", str(ctx.exception))

    def test_reasoning_model_that_never_answers_reports_why(self):
        from factory.llm import LLMError
        os.environ.update(DATABRICKS_HOST=self.url, DATABRICKS_CLIENT_ID="sp-id", DATABRICKS_CLIENT_SECRET="sp-secret")
        self.think_until = 10**9
        with self.assertRaises(LLMError) as ctx:
            self.hi(self.llm({}, {"max_tokens": 4096, "max_tokens_cap": 8192}))
        self.assertIn("finish_reason=length", str(ctx.exception))
        self.assertIn("reasoning", str(ctx.exception))

    def test_scope_can_match_a_scoped_secret_or_be_left_out(self):
        os.environ.update(DATABRICKS_HOST=self.url, DATABRICKS_CLIENT_ID="sp-id", DATABRICKS_CLIENT_SECRET="sp-secret")
        self.hi(self.llm({"oauth_scope": "model-serving"}))
        self.hi(self.llm({"oauth_scope": ""}))
        self.assertIn("scope=model-serving", self.token_requests[0][1])
        self.assertEqual(self.token_requests[1][1], "grant_type=client_credentials")

    def test_expired_oauth_token_is_renewed_once(self):
        os.environ.update(DATABRICKS_HOST=self.url, DATABRICKS_CLIENT_ID="sp-id", DATABRICKS_CLIENT_SECRET="sp-secret")
        llm = self.llm({})
        self.hi(llm)
        self.reject_next = 1
        self.hi(llm)
        self.assertEqual(len(self.token_requests), 2)
        self.assertEqual(self.seen[-1][1], "Bearer oauth-2")

    def test_wrong_client_secret_is_a_clear_error(self):
        from factory.llm import LLMError
        os.environ.update(DATABRICKS_HOST=self.url, DATABRICKS_CLIENT_ID="sp-id", DATABRICKS_CLIENT_SECRET="wrong")
        with self.assertRaises(LLMError) as ctx:
            self.hi(self.llm({}))
        self.assertIn("OAuth token request refused", str(ctx.exception))
        self.assertNotIn("wrong", str(ctx.exception))                              # the secret is never echoed
        self.assertEqual(self.seen, [])

    def test_one_gateway_many_models_per_agent(self):
        os.environ.update(DATABRICKS_HOST=self.url, DATABRICKS_CLIENT_ID="sp-id", DATABRICKS_CLIENT_SECRET="sp-secret")
        llm = self.llm({}, models={"a": {"provider": "databricks", "model": "model-a"},
                                   "b": {"provider": "databricks", "model": "model-b"}})
        llm.cfg.roles["reviewer"] = ["b"]
        self.hi(llm)
        llm.chat("reviewer", [{"role": "user", "content": "hi"}])
        self.assertEqual([x[2] for x in self.seen], ["model-a", "model-b"])
        self.assertEqual({x[0] for x in self.seen}, {"/ai-gateway/mlflow/v1/chat/completions"})

    def test_serving_endpoint_with_personal_token(self):
        os.environ["DATABRICKS_TOKEN"] = "dapi-test"
        self.hi(self.llm({"host": self.url, "api": "serving"}))
        self.assertEqual(self.seen[0], ("/serving-endpoints/chat/completions", "Bearer dapi-test", "my-model"))

    def test_missing_credentials_is_a_clear_error(self):
        from factory.llm import LLMError
        with self.assertRaises(LLMError) as ctx:
            self.hi(self.llm({"host": self.url}))
        self.assertIn("DATABRICKS_CLIENT_ID", str(ctx.exception))
        self.assertEqual(self.seen, [])

    def test_env_file_and_local_file(self):
        (self.tmp / ".env").write_text(
            f"# comment\nDATABRICKS_HOST={self.url}\nDATABRICKS_CLIENT_ID=sp-id\nDATABRICKS_CLIENT_SECRET='sp-secret'\n",
            encoding="utf-8")
        (self.tmp / "f.toml").write_text(
            '[databricks]\napi = "gateway"\n[models.a]\nprovider = "databricks"\nmodel = "ep-a"\n'
            '[models.b]\nprovider = "databricks"\nmodel = "ep-b"\n[roles]\nbuilder = ["a"]\n', encoding="utf-8")
        (self.tmp / "f.local.toml").write_text('[roles]\nbuilder = ["b"]\n', encoding="utf-8")
        from factory.llm import LLM
        cfg = config_mod.load(self.tmp / "f.toml")
        self.assertEqual(sorted(cfg.env_loaded), ["DATABRICKS_CLIENT_ID", "DATABRICKS_CLIENT_SECRET", "DATABRICKS_HOST"])
        self.assertEqual(cfg.roles["builder"], ["b"])
        LLM(cfg, RunLog(self.tmp)).chat("builder", [{"role": "user", "content": "hi"}])
        self.assertEqual(self.seen[0][1:], ("Bearer oauth-1", "ep-b"))

    def test_agents_never_see_databricks_credentials(self):
        from factory.tools import clean_env
        os.environ.update(DATABRICKS_HOST="h", DATABRICKS_CLIENT_ID="i", DATABRICKS_CLIENT_SECRET="s")
        env = clean_env()
        self.assertFalse([k for k in env if k.startswith("DATABRICKS_")])


if __name__ == "__main__":
    unittest.main()
