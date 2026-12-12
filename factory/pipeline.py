"""Five phases: REQUIREMENTS -> DESIGN -> DEVELOP -> TEST -> DEPLOY.

  REQUIREMENTS  Manager (model) + a person. The only phase that takes human input: the Manager asks
                questions in the terminal, drafts a spec, and the person approves it (or asks for changes).
  DESIGN        Architect (model) turns the approved spec into <=7 tasks with depends_on (a plan, nothing else);
                the Tester (model) then writes visible + hidden tests from the spec, before any code exists.
                It cannot run or edit code; the factory runs the tests after the Builder is done.
  DEVELOP       per task, in order: Builder -> checks -> Reviewer -> commit. A task whose dependency got
                stuck is skipped without spending tokens.
  TEST          every check again with all tests blocking (hidden tests included), plus fix rounds.
  DEPLOY        push the branch to the git repo in factory.toml [deploy] git_url, then the optional
                command + health check. Off by default.

After the spec is approved nothing waits for a person; progress goes to status.md and events.jsonl.

Deterministic control lives here, in plain Python: ordering, retries, budgets, git, status. Models are
only called for judgement (plan, tests, code, review). A failed check sends work back; it never goes
forward. Nobody marks their own homework: the Tester works from the requirement before any code
exists, hidden tests are kept away from the Builder, and a different agent reviews the diff.
"""
from __future__ import annotations

import json
import shutil
import time
import traceback
from pathlib import Path

from . import gitops, intake
from .deploy import DeployResult, run_deploy
from .agent import AgentResult, _json_objects, run_agent
from .config import Config, PHASES
from .llm import LLM, BudgetExceeded, LLMError
from .report import DONE, WAITING, WORKING, Credentials, FactoryFloor, _safe_url
from .runlog import RunLog
from .skills import Skills
from .stations import Checker
from .status import RunState, StatusReporter
from .tools import Tools, truncate

VISIBLE, HIDDEN = intake.VISIBLE_DIR, intake.HIDDEN_DIR


class TimeUp(Exception):
    pass


class SpecNotApproved(Exception):
    pass


def as_dict(result) -> dict | None:
    if isinstance(result, dict):
        return result
    if isinstance(result, str):
        for obj in _json_objects(result):
            if isinstance(obj, dict):
                return obj
    return None


class Pipeline:
    def __init__(self, cfg: Config, repo: str, problem: str, run_dir: Path, factory_root: Path, *,
                 llm: LLM | None = None, ask=None, say=None, report_creds: Credentials | None = None):
        self.cfg, self.repo, self.problem = cfg, repo, problem.strip()
        self.run_dir = Path(run_dir).resolve()
        self.root = Path(factory_root).resolve()
        self.log = RunLog(self.run_dir)
        self.llm = llm or LLM(cfg, self.log)
        self.state = RunState(team=cfg.get("team"), run_id=self.run_dir.name)
        self.status = StatusReporter(self.state, self.log, self.run_dir, cfg.get("status_interval_sec"))
        self.ws = self.run_dir / "workspace"
        self.stash = self.run_dir / "stash"
        # ask(prompt) -> str reads one answer from a person; None means nobody is there (auto mode)
        self.ask = ask if cfg.requirements["mode"] == "interactive" else None
        # Factory Floor reporting (heartbeat every minute from the start of requirements); off without credentials
        self.interventions = 0
        self.agents_active = 0
        self.waiting = False
        self.reporter: FactoryFloor | None = None
        rp = cfg.reporting
        if report_creds and rp["enabled"]:
            self.reporter = FactoryFloor(rp["url"], report_creds, self._floor_snapshot, stages=list(PHASES),
                                         interval=rp["interval_sec"],
                                         on_error=lambda m: self.log.event("report_error", error=m))
        if self.ask:
            self.ask = self._counted(self.ask)
        self.say = say or print
        self.agents_md = (self.root / "AGENTS.md").read_text(encoding="utf-8") if (self.root / "AGENTS.md").exists() else ""
        self.t0 = time.time()
        self.branch = ""
        self.plan: dict = {}
        self.info: dict = {}
        self.skills = Skills()
        self.checker: Checker | None = None
        self.spec: dict = {}
        self.spec_md = ""
        self.qa: list[tuple[str, str]] = []
        self.asked = 0   # questions put to the person so far (change requests are not counted)
        self.phases: list[dict] = []
        self.deploy_result = DeployResult("skipped", "not reached")
        self.repo_rules = ""
        self.repo_summary = ""
        self.task_log: list[dict] = []
        self.notes: list[str] = []

    # ================================ entry point ===============================================
    def run(self) -> dict:
        self.status.start()
        outcome = "partial"
        try:
            self._setup()
            self._intake()
            if self.reporter:
                self.reporter.start()
            self._phase("requirements", self._requirements)
            self._phase("design", self._design)
            self._phase("develop", self._build_all)
            gate_ok = self._phase("test", self._final_gate)
            self.deploy_result = self._phase("deploy", lambda: self._deploy(gate_ok))
            blocked = [t for t in self.task_log if t["status"] in ("stuck", "skipped")]
            ok = gate_ok and not blocked and self.deploy_result.status != "failed"
            outcome = "complete" if ok else "partial"
        except BudgetExceeded as e:
            outcome = f"stopped: {e}"
        except TimeUp:
            outcome = "stopped: time limit reached"
        except SpecNotApproved as e:
            outcome = f"stopped: {e}"
        except LLMError as e:
            outcome = f"stopped: model unavailable ({e})"
        except Exception as e:  # keep the trail even on a crash
            self.log.event("crash", error=repr(e), trace=traceback.format_exc()[-1500:])
            outcome = f"crashed: {e!r}"
        except KeyboardInterrupt:
            outcome = "stopped: interrupted"
        return self._finalize(outcome)

    def _phase(self, name: str, fn):
        """Run one phase: stamp it on every log event, time it, and record how it ended."""
        self.log.phase = name
        self.state.set(stage=name)
        self._report_change()
        n = len(self.phases) + 1
        self.say(f"\n=== phase {n} of 5: {name.upper()} ===")
        self.log.event("phase_start", name=name)
        rec = {"phase": name, "status": "running", "sec": 0}
        self.phases.append(rec)
        t0 = time.time()
        try:
            out = fn()
        except BaseException:
            rec.update(status="stopped", sec=round(time.time() - t0))
            self.log.event("phase_end", name=name, status="stopped")
            raise
        status = {False: "failed", None: "done"}.get(out, "done") if not isinstance(out, DeployResult) else out.status
        rec.update(status=status, sec=round(time.time() - t0))
        self.log.event("phase_end", name=name, status=status, sec=rec["sec"])
        return out

    # ================================ stages ====================================================
    # ---------------------------------------- SETUP (no model) -------------------------------------
    def _setup(self) -> None:
        self.state.set(stage="setup", station="intake")
        self.branch = gitops.prepare_workspace(self.repo, self.ws, self.run_dir.name)
        self.stash.mkdir(parents=True, exist_ok=True)
        self.log.event("setup", repo=self.repo, branch=self.branch)

    def _intake(self) -> None:
        self.state.set(station="intake")
        self.info = intake.detect(self.ws)
        self.repo_summary = intake.summarize(self.ws, self.info)
        self.repo_rules = intake.repo_instructions(self.ws)
        (self.run_dir / "repo-summary.md").write_text(self.repo_summary, encoding="utf-8")
        self.skills = Skills.load(self.root / "skills", self.ws)
        rules = Checker.load_rules(self.root / "rules.toml", self.ws)
        self.checker = Checker(self.ws, self.info, self.cfg, rules, self.stash, self.log)
        self.checker.run_baseline()
        self.log.event("intake", stacks=self.info["stacks"], test_cmd=self.info["test_cmd"],
                       baseline=self.checker.baseline, skills=self.skills.names())

    # ---------------------------------------- REQUIREMENTS (the only phase with a person) ----------
    def _requirements(self) -> None:
        rq = self.cfg.requirements
        self.state.set(station="requirements", task_title="agreeing the requirement")
        if not self.ask:
            self.notes.append("Requirements ran without a person (auto mode): the Manager's assumptions were used.")
        approvals = invalid = 0
        change_request, why = "", ""
        while True:
            self._check_time()
            can_ask = bool(self.ask) and self.asked < rq["max_questions"]
            res = self._agent("manager", self._tools("manager"), self._manager_msg(can_ask, change_request, why))
            spec, why = self._validate_spec(res.result if res.ok else None)
            if spec is None or (not spec["acceptance"] and not (spec["questions"] and can_ask)):
                invalid += 1
                why = why or "the spec needs a non-empty acceptance list"
                self.log.event("spec_invalid", attempt=invalid, why=why)
                if invalid >= 3:
                    spec = self._fallback_spec()
                    self.notes.append("The Manager did not produce a valid spec; the raw requirement was used.")
                else:
                    continue
            why = ""
            if spec["questions"] and can_ask:
                # one question per round: the next one is chosen after reading this answer
                self._ask_questions(spec["questions"][:1])
                continue
            if spec["questions"]:  # questions left that nobody could answer
                self.notes.append("Unanswered questions (the Manager assumed instead): " + "; ".join(spec["questions"]))
            self._save_spec(spec)
            if not (self.ask and rq["require_approval"]):
                break
            verdict = self._approve(spec)
            if verdict is True:
                self.log.event("spec_approved", version=approvals + 1)
                self.say("Spec approved. From here the factory runs on its own; watch status.md for progress.")
                break
            approvals += 1
            if approvals > rq["max_rounds"]:
                raise SpecNotApproved("the person did not approve the spec after "
                                      f"{rq['max_rounds']} rounds of changes")
            change_request = verdict
            self.qa.append(("Change requested at the approval step", verdict))
            self._log_conversation("CHANGE REQUEST", verdict)
        self.log.event("requirements", acceptance=len(self.spec["acceptance"]), questions_answered=len(self.qa))

    def _manager_msg(self, can_ask: bool, change_request: str, why: str) -> str:
        parts = [f"REQUIREMENT (as given):\n{self.problem}",
                 f"REPO SUMMARY:\n{truncate(self.repo_summary, 3500)}"]
        if self.qa:
            parts.append("ANSWERS FROM THE PERSON SO FAR:\n" + "\n".join(f"Q: {q}\nA: {a}" for q, a in self.qa))
        if self.spec:
            parts.append("YOUR PREVIOUS SPEC:\n" + json.dumps({k: v for k, v in self.spec.items() if k != "questions"}))
        if change_request:
            parts.append(f"THE PERSON DID NOT APPROVE IT AND ASKED FOR THESE CHANGES:\n{change_request}")
        if can_ask:
            parts.append(f"MODE: a person is available. Questions asked so far: {self.asked} of "
                         f"{self.cfg.requirements['max_questions']}. If something important is still open, ask exactly ONE "
                         "more question: put it alone in `questions`. Pick the most important unresolved point and take "
                         "every answer above into account (an answer can settle other points, so do not ask what it already "
                         "covers, and never repeat or contradict it). Only ask something whose wrong guess would mean "
                         "building the wrong thing. If nothing like that is left, leave `questions` empty and fill in the "
                         "full spec.")
        else:
            parts.append("MODE: no more questions can be asked. Leave `questions` empty, make reasonable assumptions, "
                         "list them in `assumptions`, and fill in the full spec.")
        if why:
            parts.append(f"Your previous reply was rejected: {why}. Return a valid spec.")
        return "\n\n".join(parts)

    def _ask_questions(self, questions: list[str]) -> None:
        self.state.set(stuck_on="waiting for a person to answer questions")
        if not self.asked:
            self.say("\nThe Manager will ask a few questions, one at a time. Press Enter on an empty line to let it assume.")
        for q in questions:
            self.asked += 1
            self.say(f"\nQ{self.asked}. {q}")
            a = self._read_person("> ")
            a = a or "(no answer: use your best assumption and list it)"
            self.qa.append((q, a))
            self._log_conversation(f"Q{self.asked}. {q}", a)
        self.state.set(stuck_on="nothing")
        self.log.event("questions_answered", count=len(questions))

    def _approve(self, spec: dict):
        self.state.set(stuck_on="waiting for a person to approve the spec")
        self.say("\n" + self.spec_md)
        self.say(f"(saved as {self.run_dir / 'requirements.md'})")
        a = self._read_person("\nApprove this spec? Type y to approve, or describe what to change: ")
        self.state.set(stuck_on="nothing")
        if a.strip().lower() in ("y", "yes", "approve", "approved", "ok"):
            self._log_conversation("APPROVAL", "approved")
            return True
        return a.strip() or "Please revise the spec; it was not approved."

    def _read_person(self, prompt: str) -> str:
        try:
            return (self.ask(prompt) or "").strip()
        except EOFError:  # input closed: carry on without a person
            self.ask = None
            self.notes.append("Input closed during requirements; continued on assumptions.")
            return "y"

    def _log_conversation(self, q: str, a: str) -> None:
        with open(self.run_dir / "conversation.md", "a", encoding="utf-8") as f:
            f.write(f"**{q}**\n\n{a}\n\n")

    def _validate_spec(self, result) -> tuple[dict | None, str]:
        d = as_dict(result)
        if not d:
            return None, "result was not a JSON object"
        lst = lambda k, n: [str(x) for x in (d.get(k) or []) if str(x).strip()][:n]  # noqa: E731
        return {"summary": str(d.get("summary", ""))[:600], "in_scope": lst("in_scope", 12),
                "out_of_scope": lst("out_of_scope", 12), "assumptions": lst("assumptions", 12),
                "acceptance": lst("acceptance", 20), "questions": lst("questions", 10)}, ""

    def _fallback_spec(self) -> dict:
        return {"summary": self.problem[:600], "in_scope": [], "out_of_scope": [], "assumptions": [],
                "acceptance": [], "questions": []}

    def _save_spec(self, spec: dict) -> None:
        self.spec = spec
        sec = lambda title, items: [f"## {title}"] + ([f"- {x}" for x in items] or ["- (none)"]) + [""]  # noqa: E731
        lines = ["# Requirements spec", "", spec["summary"] or "(no summary)", ""]
        lines += sec("In scope", spec["in_scope"]) + sec("Out of scope", spec["out_of_scope"])
        lines += sec("Acceptance (must be true when done)", spec["acceptance"])
        lines += sec("Assumptions (approving the spec approves these)", spec["assumptions"])
        if self.qa:
            lines += ["## Questions and answers"] + [f"- **{q}** {a}" for q, a in self.qa] + [""]
        self.spec_md = "\n".join(lines)
        (self.run_dir / "requirements.md").write_text(self.spec_md, encoding="utf-8")
        (self.run_dir / "spec.json").write_text(json.dumps(spec, indent=2), encoding="utf-8")

    def requirement_text(self, limit: int = 3500) -> str:
        """What every later agent is told the job is: the original text plus the agreed spec."""
        return truncate(f"{self.problem}\n\nAGREED SPEC:\n{self.spec_md}", limit)

    # ---------------------------------------- DESIGN ------------------------------------------------
    def _design(self) -> None:
        self.state.set(station="design", task_title="designing the solution")
        plan, why = None, ""
        for attempt in range(3):
            self._check_time()
            user = (f"REQUIREMENT:\n{self.requirement_text()}\n\nREPO SUMMARY:\n{truncate(self.repo_summary, 3500)}")
            if why:
                user += f"\n\nYour previous design was rejected: {why}. Return a valid design."
            res = self._agent("architect", self._tools("architect"), user)
            plan, why = self._validate_plan(res.result if res.ok else None)
            if plan:
                break
            self.log.event("design_invalid", attempt=attempt, why=why)
        if not plan:
            self.notes.append("The Architect did not produce a valid design; fell back to a single task.")
            plan = {"interface": "",
                    "tasks": [{"id": 1, "title": "Implement the requirement", "description": self.problem[:700],
                               "skills": [], "files": [], "depends_on": []}], "needs_ui": False}
        plan["acceptance"] = self.spec.get("acceptance", [])
        plan["assumptions"] = self.spec.get("assumptions", [])
        self.plan = plan
        (self.run_dir / "plan.json").write_text(json.dumps(plan, indent=2), encoding="utf-8")
        (self.run_dir / "design.md").write_text(self._design_md(plan), encoding="utf-8")
        self.state.set(task_total=len(plan["tasks"]))
        for t in plan["tasks"]:
            dep = f" (after task {', '.join(map(str, t['depends_on']))})" if t["depends_on"] else ""
            self.say(f"  task {t['id']}: {t['title']}{dep}")
        self.log.event("design", tasks=[t["title"] for t in plan["tasks"]],
                       depends_on={t["id"]: t["depends_on"] for t in plan["tasks"]})
        self._write_tests()

    def _design_md(self, plan: dict) -> str:
        lines = ["# Plan", ""]
        if plan.get("interface"):
            lines += ["## Interface", plan["interface"], ""]
        lines.append("## Tasks")
        for t in plan["tasks"]:
            dep = f" (after {', '.join(map(str, t['depends_on']))})" if t["depends_on"] else ""
            lines.append(f"{t['id']}. **{t['title']}**{dep}: {t['description']}")
        return "\n".join(lines) + "\n"

    def _write_tests(self) -> None:
        self._check_time()
        cmd_v = intake.factory_test_command(self.info, "visible") or "(none)"
        cmd_h = intake.factory_test_command(self.info, "hidden") or "(none)"
        self.state.set(station="test-design", task_title="writing tests from the spec")
        user = (f"REQUIREMENT:\n{self.requirement_text()}\n\nACCEPTANCE:\n" + "\n".join(f"- {a}" for a in self.plan["acceptance"])
                + (f"\n\nINTERFACE (use these names):\n{truncate(self.plan['interface'], 800)}"
                   if self.plan.get("interface") else "")
                + f"\n\nTEST FRAMEWORK: {self.info.get('test_hint') or 'unknown - follow the repo'}"
                + f"\nThe factory runs your tests with:\n  visible: {cmd_v}\n  hidden:  {cmd_h}"
                + f"\n\nREPO SUMMARY:\n{truncate(self.repo_summary, 1800)}")
        res = self._agent("tester", self._tools("tester"), user)
        if not res.ok:
            self.notes.append(f"Tester ended early: {res.reason}")
        bad = self._test_syntax_errors()
        if bad:  # the Tester cannot run its files, so the factory checks they at least parse
            self.log.event("tests_invalid", errors=bad)
            self._agent("tester", self._tools("tester"),
                        user + "\n\nYOUR TEST FILES HAVE SYNTAX ERRORS. Rewrite only these files, correctly:\n" + "\n".join(bad))
            for rel in {e.split(":", 1)[0] for e in self._test_syntax_errors()}:
                (self.ws / rel).unlink(missing_ok=True)   # a broken test file would block the Builder forever
                self.notes.append(f"Removed {rel}: it still had syntax errors after one rewrite.")
        hidden = self.ws / HIDDEN
        if hidden.is_dir():
            dst = self.stash / "hidden"
            if dst.exists():
                shutil.rmtree(dst)
            shutil.move(str(hidden), str(dst))
        if (self.ws / VISIBLE).is_dir() and gitops.commit_all(self.ws, "factory: acceptance tests (visible)"):
            self.state.set(commits=self.state.commits + 1)
        if not (self.ws / VISIBLE).is_dir() and not (self.stash / "hidden").is_dir():
            self.notes.append("The Tester wrote no tests; only the repo's own tests and rules guard this run.")

    def _test_syntax_errors(self) -> list[str]:
        """Python test files that do not parse, as 'path:line: message' (other languages are not checked)."""
        errs = []
        for d in (VISIBLE, HIDDEN):
            for f in sorted((self.ws / d).rglob("*.py")) if (self.ws / d).is_dir() else []:
                try:
                    compile(f.read_text(encoding="utf-8", errors="replace"), str(f), "exec")
                except SyntaxError as e:
                    errs.append(f"{f.relative_to(self.ws).as_posix()}:{e.lineno}: {e.msg}")
        return errs

    # ---------------------------------------- DEVELOP -----------------------------------------------
    def _build_all(self) -> None:
        tasks = self.plan["tasks"]
        blocked: set[int] = set()  # ids of tasks that got stuck or were skipped
        for i, task in enumerate(tasks, 1):
            self._check_time()
            self.state.set(task_index=i, task_title=task["title"], station="build")
            bad = [d for d in task.get("depends_on", []) if d in blocked]
            if bad:
                blocked.add(task["id"])
                reason = f"depends on task {', '.join(map(str, bad))}, which did not finish"
                self.task_log.append({"id": task["id"], "title": task["title"], "attempts": 0,
                                      "status": "skipped", "concerns": [], "reason": reason})
                self.log.event("task_skipped", task=task["id"], reason=reason)
                self.say(f"  task {i}/{len(tasks)} skipped: {reason}")
                continue
            final = i == len(tasks)
            ok, attempts, concerns = self._work(task, final)
            self.task_log.append({"id": task["id"], "title": task["title"], "attempts": attempts,
                                  "status": "done" if ok else "stuck", "concerns": concerns})
            self.say(f"  task {i}/{len(tasks)} {'done' if ok else 'STUCK'} after {attempts} attempt(s): {task['title']}")
            if not ok:
                blocked.add(task["id"])
                self.state.set(stuck_on=f"task {i}: {task['title']}")
            else:
                self.state.set(stuck_on="nothing")

    # ---------------------------------------- TEST --------------------------------------------------
    def _final_gate(self) -> bool:
        self.state.set(station="test", task_title="final checks, all tests blocking")
        results = self.checker.run_all(final=True)
        self._update_tests(results)
        fails = Checker.blocking_failures(results)
        rounds = 0
        while fails and rounds < self.cfg.get("max_final_fix_rounds"):
            self._check_time()
            rounds += 1
            fix = {"id": f"fix{rounds}", "title": f"fix failing checks (round {rounds})",
                   "description": "The final checks still fail. Make them pass without breaking anything else.",
                   "skills": sorted({s for t in self.plan["tasks"] for s in t.get("skills", [])}), "files": []}
            self.state.set(task_title=fix["title"], station="build")
            ok, attempts, concerns = self._work(fix, final=True, attempts=1, feedback=Checker.feedback(results))
            self.task_log.append({"id": fix["id"], "title": fix["title"], "attempts": attempts,
                                  "status": "done" if ok else "stuck", "concerns": concerns})
            results = self.checker.run_all(final=True)
            self._update_tests(results)
            fails = Checker.blocking_failures(results)
        if fails:
            self.state.set(stuck_on="final checks failing: " + ", ".join(r.name for r in fails))
            self.notes.append("Final gate failed: " + "; ".join(f"{r.name} ({r.summary})" for r in fails))
        else:
            self.state.set(stuck_on="nothing")
        self.say(f"  tests: {self.state.tests_pass} of {self.state.tests_total} passing; "
                 f"{'all checks pass' if not fails else 'still failing: ' + ', '.join(r.name for r in fails)}")
        return not fails

    # ---------------------------------------- DEPLOY ------------------------------------------------
    def _deploy(self, tests_passed: bool) -> DeployResult:
        self.state.set(station="deploy", task_title="deploying")
        res = run_deploy(self.cfg.deploy, self.ws, self.run_dir / "deploy.log", tests_passed, self.branch)
        self.log.event("deploy", status=res.status, detail=res.detail)
        self.say(f"  deploy {res.status}: {res.detail}")
        if res.status == "failed":
            self.notes.append(f"Deploy failed: {res.detail}")
        return res

    # ================================ one unit of work ==========================================
    def _work(self, task: dict, final: bool, attempts: int | None = None, feedback: str = "") -> tuple[bool, int, list]:
        n = attempts or self.cfg.get("max_attempts_per_task")
        for attempt in range(1, n + 1):
            self._check_time()
            self.state.set(station="build")
            bres = self._agent("builder", self._tools("builder"), self._builder_msg(task, feedback),
                               only_skills=task.get("skills") or [])
            early = f"(your previous session ended early: {bres.reason})\n" if not bres.ok else ""
            self.state.set(station="test")
            results = self.checker.run_all(final=final)
            self._update_tests(results)
            fails = Checker.blocking_failures(results)
            if fails:
                feedback = early + Checker.feedback(results)
                self.log.event("attempt_failed", task=task["id"], attempt=attempt,
                               stations=[r.name for r in fails], feedback_sent=feedback[:700])
                continue
            self.state.set(station="review")
            verdict, issues = self._review(task, results)
            if verdict == "reject" and attempt < n:
                feedback = early + "REVIEWER REJECTED:\n- " + truncate("\n- ".join(issues), 1800)
                self.log.event("review_rejected", task=task["id"], attempt=attempt, issues=issues)
                continue
            concerns = issues if verdict == "reject" else []
            if gitops.commit_all(self.ws, f"factory: task {task['id']} - {task['title']}"):
                self.state.set(commits=self.state.commits + 1)
            self.log.event("task_done", task=task["id"], attempts=attempt, concerns=concerns)
            return True, attempt, concerns
        gitops.discard_changes(self.ws)
        self.log.event("task_stuck", task=task["id"], attempts=n)
        return False, n, []

    def _builder_msg(self, task: dict, feedback: str) -> str:
        parts = [f"TASK {task['id']}: {task['title']}\n{task.get('description', '')}"]
        if task.get("files"):
            parts.append("Likely files: " + ", ".join(task["files"]))
        parts.append("WHOLE REQUIREMENT:\n" + self.requirement_text(2500))
        if self.plan["acceptance"]:
            parts.append("ACCEPTANCE:\n" + "\n".join(f"- {a}" for a in self.plan["acceptance"]))
        cmd = intake.factory_test_command(self.info, "visible")
        if cmd and (self.ws / VISIBLE).is_dir():
            parts.append(f"VISIBLE TESTS (read-only, run them): {cmd}")
        parts.append("REPO SUMMARY:\n" + truncate(self.repo_summary, 2200))
        bodies = self.skills.bodies(task.get("skills", []))
        if bodies:
            parts.append("SKILLS FOR THIS TASK:\n" + bodies)
        if feedback:
            parts.append("FEEDBACK FROM THE LAST ATTEMPT - fix exactly this:\n" + feedback)
        return "\n\n".join(parts)

    def _review(self, task: dict, results) -> tuple[str, list[str]]:
        diff = gitops.staged_diff(self.ws)
        if not diff.strip():
            return "approve", []
        user = (f"TASK {task['id']}: {task['title']}\n{task.get('description', '')}\n\nACCEPTANCE:\n"
                + "\n".join(f"- {a}" for a in self.plan["acceptance"])
                + f"\n\nSKILLS THAT APPLY: {', '.join(task.get('skills', [])) or '(none tagged)'}"
                + f"\n\nAUTOMATED CHECKS:\n{Checker.feedback(results, 900) or 'all passed'}"
                + f"\n\nDIFF:\n{diff}")
        try:
            res = self._agent("reviewer", self._tools("reviewer"), user)
        except LLMError as e:
            self.log.event("review_unavailable", error=str(e)[:200])
            self.notes.append("Reviewer model was unavailable for at least one task; checks alone gated it.")
            return "approve", []
        d = as_dict(res.result) if res.ok else None
        if not d or d.get("verdict") not in ("approve", "reject"):
            self.log.event("review_unparsed", reason=res.reason)
            return "approve", []
        issues = [str(x) for x in (d.get("issues") or [])][:8]
        if d["verdict"] == "reject" and not issues:
            issues = ["(reviewer gave no details)"]
        return d["verdict"], issues

    # ================================ helpers ===================================================
    def _tools(self, role: str) -> Tools:
        kw = {
            "manager": {},
            "architect": {},
            "reviewer": {},
            "tester": {"can_write": True, "write_prefixes": [VISIBLE, HIDDEN]},   # cannot run or edit code
            "builder": {"can_write": True, "deny_write": (VISIBLE, HIDDEN), "can_run": True},
        }[role]
        return Tools(self.ws, role, self.cfg, self.skills, **kw)

    def _agent(self, role: str, tools: Tools, user: str, only_skills: list[str] | None = None) -> AgentResult:
        """only_skills: show just these skills (the Builder gets only the ones its task is tagged with)."""
        skills_block = ("# Skills (one line each; call load_skill to read one)\n" + self.skills.index(only_skills)
                        if only_skills is None or only_skills else "")
        system = "\n\n".join(filter(None, [
            (self.root / "prompts" / f"{role}.md").read_text(encoding="utf-8"),
            "# Factory rules\n" + self.agents_md,
            ("# Repo instructions\n" + self.repo_rules) if self.repo_rules else "",
            skills_block,
            "# Tools\n" + tools.docs()
            + "\n\nAnswer in plain text: every reply is exactly one JSON object as shown above. "
              "Do not use native function or tool calling; the factory reads only the text of your reply.",
        ]))
        self.agents_active += 1
        try:
            res = run_agent(role, self.llm, tools, system, user, self.cfg, self.log)
        finally:
            self.agents_active -= 1
        self.log.event("agent_done", role=role, ok=res.ok, steps=res.steps, reason=res.reason)
        return res

    def _validate_plan(self, result) -> tuple[dict | None, str]:
        d = as_dict(result)
        if not d:
            return None, "result was not a JSON object"
        tasks = d.get("tasks")
        if not isinstance(tasks, list) or not tasks:
            return None, "'tasks' must be a non-empty list"
        clean = []
        for i, t in enumerate(tasks[:7], 1):
            if not isinstance(t, dict) or not t.get("title"):
                return None, f"task {i} needs a title"
            deps = []
            for x in t.get("depends_on") or []:
                try:
                    x = int(x)
                except (TypeError, ValueError):
                    continue
                if 1 <= x < i:  # only earlier tasks; anything else would deadlock the order
                    deps.append(x)
            clean.append({"id": i, "title": str(t["title"])[:80], "description": str(t.get("description", ""))[:900],
                          "skills": [s for s in (t.get("skills") or []) if s in self.skills.items],
                          "files": [str(f) for f in (t.get("files") or [])][:8], "depends_on": sorted(set(deps))})
        return {"interface": str(d.get("interface") or "")[:800], "tasks": clean,
                "needs_ui": bool(d.get("needs_ui"))}, ""

    def _update_tests(self, results) -> None:
        p, t = Checker.test_counts(results)
        if t:
            self.state.set(tests_pass=p, tests_total=t)

    def _check_time(self) -> None:
        cap = self.cfg.get("max_minutes")
        if cap and time.time() - self.t0 > cap * 60:
            raise TimeUp()

    # ================================ wrap-up ===================================================
    def _finalize(self, outcome: str) -> dict:
        try:  # keep the hidden tests in the audit trail once the work is over
            src = self.stash / "hidden"
            if src.is_dir() and self.ws.is_dir():
                dst = self.ws / HIDDEN
                if not dst.exists():
                    shutil.copytree(src, dst)
                if gitops.commit_all(self.ws, "factory: hidden acceptance tests"):
                    self.state.set(commits=self.state.commits + 1)
        except Exception as e:
            self.log.event("finalize_error", error=repr(e))
        self.state.set(done=True, outcome=outcome, stage="done", station="done", task_title="finished")
        usage = self.log.usage_summary()
        summary = {
            "run_id": self.run_dir.name, "outcome": outcome, "branch": self.branch,
            "workspace": str(self.ws), "tasks": self.task_log,
            "tests": {"passing": self.state.tests_pass, "total": self.state.tests_total},
            "commits": self.state.commits, "phases": self.phases,
            "deploy": {"status": self.deploy_result.status, "detail": self.deploy_result.detail},
            "usage": usage, "notes": self.notes,
        }
        (self.run_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
        (self.run_dir / "report.md").write_text(self._report(summary), encoding="utf-8")
        self.status.stop()
        if self.reporter:  # `done` is compulsory: it is the finish time
            self.reporter.stop()
            self.reporter.done(f"{outcome}; {self.state.tests_pass}/{self.state.tests_total} tests passing")
        return summary

    # ---------------------------------------- Factory Floor reporting -----------------------------
    def _counted(self, ask):
        """Wrap the person's input: while it waits the status is waiting_on_human, and each answer counts."""
        def wrapped(prompt):
            self.waiting = True
            self._report_change()
            try:
                return ask(prompt)
            finally:
                self.waiting = False
                self.interventions += 1
                self._report_change()
        return wrapped

    def _report_change(self) -> None:
        if self.reporter:
            self.reporter.notify_change()

    def _floor_snapshot(self) -> dict:
        s, u = self.state, self.log.usage_summary()
        done = sum(1 for t in self.task_log if t["status"] == "done")
        by_model = []
        for name, m in u["by_model"].items():
            row = {"model": m.get("model_id") or name, "input_tokens": m["tokens_in"], "output_tokens": m["tokens_out"]}
            if m["cost"]:
                row["cost_usd"] = round(m["cost"], 4)
            by_model.append(row)
        links = {}
        if _safe_url(self.cfg.deploy["git_url"]):
            links["repo"] = _safe_url(self.cfg.deploy["git_url"])
        if self.cfg.deploy["healthcheck_url"].startswith("http"):
            links["deploy"] = self.cfg.deploy["healthcheck_url"]
        return {
            "stage": s.stage, "status": WAITING if self.waiting else (DONE if s.done else WORKING),
            "now": f"{s.station}: {s.task_title}",
            "progress": {"done": done, "total": s.task_total} if s.task_total else None,
            "tests": {"passed": s.tests_pass, "failed": max(0, s.tests_total - s.tests_pass)} if s.tests_total else None,
            "agents_active": self.agents_active, "human_interventions": self.interventions,
            "links": links or None, "usage": {"llm_calls": u["llm_calls"], "by_model": by_model},
        }

    def _report(self, s: dict) -> str:
        u = s["usage"]
        lines = [f"# Factory run {s['run_id']}", "", f"**Outcome:** {s['outcome']}",
                 f"**Tests:** {s['tests']['passing']} of {s['tests']['total']} passing   **Commits:** {s['commits']}   "
                 f"**Branch:** `{s['branch']}`", f"**Workspace:** `{s['workspace']}`",
                 f"**Deploy:** {s['deploy']['status']} ({s['deploy']['detail']})", "",
                 "## Phases", "| Phase | Result | Time | Tokens in/out |", "|---|---|---|---|"]
        for p in s["phases"]:
            t = u["by_phase"].get(p["phase"], {})
            lines.append(f"| {p['phase']} | {p['status']} | {p['sec']}s | {t.get('tokens_in', 0)}/{t.get('tokens_out', 0)} |")
        lines += ["", "## Requirement", truncate(self.problem, 800), ""]
        if self.spec_md:
            lines += [self.spec_md.replace("\n## ", "\n### ").replace("# Requirements spec", "## Agreed spec", 1), ""]
        if self.plan:
            lines += ["## Plan", self.plan.get("interface") or "(interface as named in the spec)", ""]
        lines.append("## Tasks")
        for t in s["tasks"]:
            lines.append(f"- [{t['status']}] {t['id']}: {t['title']} (attempts: {t['attempts']})"
                         + (f" - {t['reason']}" if t.get("reason") else ""))
            for c in t["concerns"]:
                lines.append(f"    - reviewer concern left unresolved: {c}")
        lines += ["", "## Usage", f"- time: {u['elapsed_sec']}s, model calls: {u['llm_calls']}, "
                  f"tokens in/out: {u['tokens_in']}/{u['tokens_out']}, cost: ${u['cost_usd']:.4f}", "",
                  "| Agent | Calls | Tokens in/out | Cost |", "|---|---|---|---|"]
        for role, r in u["by_role"].items():
            lines.append(f"| {role} | {r['calls']} | {r['tokens_in']}/{r['tokens_out']} | ${r['cost']:.4f} |")
        lines += ["", "| Model | Provider | Price in / out (USD per 1M tokens) | Calls | Cost |", "|---|---|---|---|---|"]
        for name, r in u["by_model"].items():
            lines.append(f"| {name} ({r.get('model_id', '')}) | {r.get('provider', '')} | "
                         f"{r.get('price_in_per_m', 0)} / {r.get('price_out_per_m', 0)} | {r['calls']} | ${r['cost']:.4f} |")
        if self.plan.get("needs_ui"):
            self.notes.append("The plan needs UI checks (phone/desktop screenshots); that station is not built yet, so UI was not machine-checked.")
        if s["notes"] or self.notes:
            lines += ["", "## Notes"] + [f"- {n}" for n in dict.fromkeys(self.notes)]
        lines += ["", "## Git log", "```", gitops.log_oneline(self.ws) if self.ws.exists() else "", "```", ""]
        return "\n".join(lines)