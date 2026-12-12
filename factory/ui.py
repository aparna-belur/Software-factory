"""Browser UI for the factory: repo link -> clone or fork -> problem statement -> the normal pipeline.

Standard library only. Serves on 127.0.0.1 and talks to the page with a few JSON endpoints. The pipeline runs in a
background thread; its `say` lines become the live log and its `ask` calls become questions in the page.
Tokens only ever live in a request body and a function argument: they are not stored, logged or returned.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import config as config_mod
from . import repo_access, report
from .pipeline import Pipeline

ROOT = Path(__file__).resolve().parent.parent
PAGE = Path(__file__).with_name("ui_page.html")
PHASE_NAMES = ("requirements", "design", "develop", "test", "deploy")
PHASE_LABELS = {"requirements": "Requirements", "design": "Design", "develop": "Develop", "test": "Test", "deploy": "Deploy"}
APPROVE_MARKER = "Approve this spec"   # the pipeline's approval prompt; everything else it asks is a question
MAX_BODY = 1_000_000


class Workflow:
    """The one flow this local tool runs at a time. All state is read through snapshot()."""

    def __init__(self, config_path: Path, runs_dir: Path, repos_dir: Path):
        self.config_path, self.runs_dir, self.repos_dir = Path(config_path), Path(runs_dir), Path(repos_dir)
        self.lock = threading.RLock()
        self.reset(force=True)

    # ------------------------------------------------------------------ state
    def reset(self, force: bool = False) -> bool:
        with self.lock:
            if not force and self.stage in ("getting_repo", "running"):
                return False
            self.stage = "need_repo"   # need_repo | getting_repo | need_credentials | need_problem | running | finished
            self.error = ""
            self.notice = ""
            self.repo_url, self.action = "", "clone"
            self.cred_host = ""
            self.repo: repo_access.RepoResult | None = None
            self.pipe: Pipeline | None = None
            self.summary: dict | None = None
            self.report = ""
            self.log: list[str] = []
            self.since_ask: list[str] = []
            self.pending: dict | None = None
            self._answer: str | None = None
            self._answered = threading.Event()
            self._ask_n = 0
            return True

    def missing_model_keys(self) -> list[str]:
        try:
            cfg = config_mod.load(self.config_path)
        except Exception:
            return []
        names = {n for ns in cfg.roles.values() for n in ns}
        keys = {cfg.models[n].get("api_key_env") for n in names if cfg.models[n].get("provider", "openai_compat") == "openai_compat"}
        return sorted(k for k in keys if k and not os.environ.get(k))

    def snapshot(self, since: int = 0) -> dict:
        with self.lock:
            snap = {
                "stage": self.stage, "error": self.error, "notice": self.notice,
                "repo_url": self.repo_url, "action": self.action, "cred_host": self.cred_host,
                "token_url": "https://github.com/settings/tokens" if self.cred_host == "github.com" else "",
                "env_token": any(os.environ.get(n) for n in repo_access.TOKEN_ENV_VARS),
                "repo": None, "missing_keys": [], "run": None,
                "log": self.log[since:], "log_len": len(self.log), "pending": self.pending,
            }
            if self.repo:
                snap["repo"] = {"path": str(self.repo.path), "what": self.repo.describe(), "fork_name": self.repo.fork_name}
            if self.stage == "need_problem":
                snap["missing_keys"] = self.missing_model_keys()
            if self.pipe:
                st = self.pipe.state
                phases = {p["phase"]: p for p in self.pipe.phases}
                snap["run"] = {
                    "run_id": self.pipe.run_dir.name, "stage": st.stage, "station": st.station,
                    "task": f"{st.task_index} of {st.task_total} · {st.task_title}" if st.task_total else st.task_title,
                    "tests": f"{st.tests_pass} of {st.tests_total} passing", "commits": st.commits,
                    "cost": f"${self.pipe.log.cost:.2f}", "stuck_on": st.stuck_on,
                    "phases": [{"name": n, "label": PHASE_LABELS[n], "status": phases.get(n, {}).get("status", "pending"),
                                "sec": phases.get(n, {}).get("sec", 0)} for n in PHASE_NAMES],
                }
            if self.stage == "finished" and self.summary:
                s = self.summary
                snap["result"] = {"outcome": s["outcome"], "branch": s["branch"], "workspace": s["workspace"],
                                  "run_dir": str(self.pipe.run_dir) if self.pipe else "", "tests": s["tests"],
                                  "commits": s["commits"], "notes": s["notes"], "report": self.report}
            return snap

    # ------------------------------------------------------------------ step 1: get the repo
    def start_repo(self, url: str, action: str, token: str = "", username: str = "") -> None:
        with self.lock:
            if self.stage in ("getting_repo", "running"):
                raise repo_access.RepoError("Something is already running.")
            try:
                url = repo_access.validate_url(url)
                if action not in ("clone", "fork"):
                    raise repo_access.RepoError("Choose Clone or Fork.")
            except repo_access.RepoError as e:
                self.error, self.stage = str(e), "need_repo"
                return
            self.repo_url, self.action, self.error, self.notice = url, action, "", ""
            self.stage = "getting_repo"
        creds = repo_access.Credentials(token.strip(), username.strip()) if token.strip() else None
        threading.Thread(target=self._get_repo, args=(url, action, creds), daemon=True).start()

    def _get_repo(self, url, action, creds) -> None:
        try:
            result = repo_access.get_repo(url, action, self.repos_dir, creds)
            with self.lock:
                self.repo, self.stage = result, "need_problem"
        except repo_access.NeedsCredentials as e:
            with self.lock:
                self.stage, self.cred_host, self.error = "need_credentials", e.host, str(e)
        except repo_access.RepoError as e:
            with self.lock:
                self.stage, self.cred_host, self.error = "need_repo", "", str(e)
        except Exception as e:  # never leave the page spinning
            with self.lock:
                self.stage, self.error = "need_repo", f"Unexpected problem: {type(e).__name__}"

    # ------------------------------------------------------------------ step 2: run the factory
    def set_model_key(self, name: str, value: str) -> None:
        if name not in self.missing_model_keys() or not value.strip():
            raise repo_access.RepoError("That key is not one this setup needs.")
        os.environ[name] = value.strip()   # this process only; add it to .env to keep it

    def start_run(self, problem: str, skip_questions: bool = False) -> None:
        with self.lock:
            if self.stage != "need_problem" or not self.repo:
                raise repo_access.RepoError("Choose a repository first.")
            problem = problem.strip()
            if len(problem) < 10:
                raise repo_access.RepoError("Describe the problem in a sentence or two at least.")
            missing = self.missing_model_keys()
            if missing:
                raise repo_access.RepoError("Add the model key first: " + ", ".join(missing))
            cfg = config_mod.load(self.config_path)
            cfg.requirements["mode"] = "auto" if skip_questions else "interactive"
            slug = re.sub(r"[^a-z0-9]+", "-", problem.lower())[:24].strip("-") or "run"
            run_dir = self.runs_dir.resolve() / f"{time.strftime('%Y%m%d-%H%M%S')}-{slug}"
            self.pipe = Pipeline(cfg, str(self.repo.path), problem, run_dir, ROOT, ask=self._ask, say=self._say,
                                 report_creds=report.credentials_from_env())
            self.log, self.since_ask, self.pending, self.error = [], [], None, ""
            self.stage = "running"
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            summary = self.pipe.run()
        except Exception as e:  # Pipeline.run keeps its own trail; this is the last resort
            summary = {"outcome": f"crashed: {e!r}", "branch": "", "workspace": "", "tests": {"passing": 0, "total": 0},
                       "commits": 0, "notes": []}
        report = ""
        try:
            report = (self.pipe.run_dir / "report.md").read_text(encoding="utf-8")[:30000]
        except OSError:
            pass
        with self.lock:
            self.summary, self.report, self.pending, self.stage = summary, report, None, "finished"

    def _say(self, *args, **_kw) -> None:
        lines = " ".join(str(a) for a in args).split("\n")
        with self.lock:
            self.log.extend(lines)
            self.since_ask.extend(lines)

    def _ask(self, prompt: str = "") -> str:
        """Called on the pipeline thread: show the question in the page and wait for the answer."""
        with self.lock:
            self._ask_n += 1
            text = "\n".join(self.since_ask).strip()
            self.since_ask = []
            if APPROVE_MARKER in prompt:
                kind, shown = "approve", text
            else:
                kind = "question"
                found = [m.group(1) for m in (re.match(r"^Q\d+\.\s*(.*)$", l) for l in text.splitlines()) if m]
                shown = found[-1] if found else text
            self._answer = None
            self._answered.clear()
            self.pending = {"id": self._ask_n, "kind": kind, "text": shown}
        self._answered.wait()
        with self.lock:
            self.pending = None
            return self._answer or ""

    def answer(self, ask_id: int, text: str) -> None:
        with self.lock:
            if not self.pending or self.pending["id"] != ask_id:
                raise repo_access.RepoError("That question is no longer waiting for an answer.")
            if self.pending["kind"] == "approve" and not text.strip():
                raise repo_access.RepoError("Press Approve, or describe what to change.")
            self._answer = text
            self._answered.set()


# ====================================================================== HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "SoftwareFactoryUI"
    wf: Workflow  # set on the server

    def log_message(self, *args):  # bodies can hold tokens; keep the console quiet
        pass

    def _local_only(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0]
        origin = self.headers.get("Origin")
        if host not in ("localhost", "127.0.0.1", "[::1]"):
            return False
        return not origin or (urlparse(origin).hostname or "") in ("localhost", "127.0.0.1", "::1")

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, data: dict) -> None:
        self._send(code, json.dumps(data).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self):
        if not self._local_only():
            return self._json(403, {"error": "local access only"})
        u = urlparse(self.path)
        if u.path == "/":
            return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        if u.path == "/api/state":
            since = int((parse_qs(u.query).get("since") or ["0"])[0] or 0)
            return self._json(200, self.wf.snapshot(since))
        self._json(404, {"error": "not found"})

    def do_POST(self):
        if not self._local_only():
            return self._json(403, {"error": "local access only"})
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self._json(415, {"error": "JSON only"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                return self._json(413, {"error": "too large"})
            data = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            return self._json(400, {"error": "bad request"})
        wf, path = self.wf, urlparse(self.path).path
        try:
            if path == "/api/repo":
                wf.start_repo(str(data.get("url", "")), str(data.get("action", "")),
                              str(data.get("token", "")), str(data.get("username", "")))
            elif path == "/api/model-key":
                wf.set_model_key(str(data.get("name", "")), str(data.get("value", "")))
            elif path == "/api/start":
                wf.start_run(str(data.get("problem", "")), bool(data.get("skip_questions")))
            elif path == "/api/answer":
                wf.answer(int(data.get("id", 0)), str(data.get("text", "")))
            elif path == "/api/reset":
                if not wf.reset():
                    return self._json(409, {"error": "A run is in progress.", **wf.snapshot()})
            else:
                return self._json(404, {"error": "not found"})
        except repo_access.RepoError as e:
            return self._json(400, {"error": str(e), **wf.snapshot()})
        except (ValueError, TypeError):
            return self._json(400, {"error": "bad request"})
        self._json(200, wf.snapshot())


def make_server(wf: Workflow, port: int = 8765) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"wf": wf})
    last: OSError | None = None
    for p in range(port, port + 20):  # first free port from `port` up; port 0 = any free port
        try:
            return ThreadingHTTPServer(("127.0.0.1", p), handler)
        except OSError as e:
            last = e
            if port == 0:
                break
    raise last or OSError("no free port")


def serve(config_path: Path, runs_dir: Path, repos_dir: Path, port: int = 8765, open_browser: bool = True) -> int:
    wf = Workflow(config_path, runs_dir, repos_dir)
    srv = make_server(wf, port)
    url = f"http://localhost:{srv.server_address[1]}/"
    print(f"Software factory UI: {url}   (Ctrl+C to stop)")
    if open_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0
