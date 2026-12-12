"""Command line: run / doctor / status."""
from __future__ import annotations

import argparse
import getpass
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import config as config_mod
from . import report
from .agent import parse_action
from .llm import LLM, LLMError
from .pipeline import Pipeline
from .runlog import RunLog

ROOT = Path(__file__).resolve().parent.parent


def _problem_text(arg: str) -> str:
    p = Path(arg)
    try:
        if p.is_file():
            return p.read_text(encoding="utf-8")
    except OSError:
        pass
    return arg


def cmd_run(a) -> int:
    cfg = config_mod.load(a.config)
    if a.team:
        cfg.run["team"] = a.team
    if a.max_minutes:
        cfg.run["max_minutes"] = a.max_minutes
    if a.mode:
        cfg.requirements["mode"] = a.mode
    if a.deploy is not None:
        cfg.deploy["enabled"] = a.deploy
    ask = None
    if cfg.requirements["mode"] == "interactive":
        if sys.stdin.isatty():
            ask = input
        else:
            print("requirements: no terminal to type into, so running in auto mode (assumptions, no questions)")
    problem = _problem_text(a.problem)
    slug = re.sub(r"[^a-z0-9]+", "-", problem.lower())[:24].strip("-") or "run"
    run_dir = Path(a.runs_dir).resolve() / f"{time.strftime('%Y%m%d-%H%M%S')}-{slug}"
    print(f"run dir: {run_dir}")
    creds = None
    if cfg.reporting["enabled"]:
        if sys.stdin.isatty():
            creds = report.ask_credentials(getpass.getpass)
        else:
            creds = report.credentials_from_env()
        print("Factory Floor: heartbeat every minute to " + cfg.reporting["url"] if creds
              else f"Factory Floor: no token ({report.TOKEN_ENV}), so nothing is reported")
    pipe = Pipeline(cfg, a.repo, problem, run_dir, ROOT, ask=ask, report_creds=creds)
    summary = pipe.run()
    print((run_dir / "status.md").read_text(encoding="utf-8"))
    print(f"outcome: {summary['outcome']}  |  report: {run_dir / 'report.md'}  |  branch: {summary['branch']}")
    return 0 if summary["outcome"] == "complete" else 1


def cmd_doctor(a) -> int:
    print(f"python {sys.version.split()[0]}  |  git: {shutil.which('git') or 'MISSING'}")
    cfg = config_mod.load(a.config)
    print(f"config: {a.config}" + (f"  (+ {cfg.local_file.name})" if cfg.local_file else ""))
    if cfg.env_loaded:
        print(".env: read " + ", ".join(cfg.env_loaded))
    llm = LLM(cfg, RunLog(Path(a.runs_dir) / "_doctor"))
    used = {n for names in cfg.roles.values() for n in names}
    bad = 0
    for name, m in cfg.models.items():
        if name not in used:
            continue
        provider = m.get("provider", "openai_compat")
        if provider == "scripted":
            print(f"[{name}] scripted provider - skipped")
            continue
        where = m.get("base_url", "")
        if provider == "databricks":
            try:
                where = llm.databricks_model(m)["base_url"]
                where += "  (auth: " + ("OAuth service principal" if llm._oauth else "personal access token") + ")"
            except Exception as e:  # missing host / token: say which
                print(f"[{name}] databricks {m.get('model')}: NOT CONFIGURED: {e}")
                bad += 1
                continue
        try:
            text, tin, tout, secs = llm.probe(name)
            act = parse_action(text)
            ok = bool(act and act["tool"] == "list_dir")
            print(f"[{name}] {provider} {m.get('model')} at {where}: reachable in {secs:.1f}s, {tin}+{tout} tokens, "
                  f"JSON-action protocol: {'OK' if ok else 'FAILED'}")
            if not ok:
                print(f"    reply was: {text[:160]!r}")
                bad += 1
        except LLMError as e:
            print(f"[{name}] {provider} {m.get('model')} at {where}: UNREACHABLE: {e}")
            bad += 1
    print("\nwhich agent uses which model (first = primary, rest = fallbacks):")
    for role, names in cfg.roles.items():
        print(f"  {role:<10} -> " + ", ".join(f"{n} ({cfg.models[n].get('model', n)})" for n in names))
    return 1 if bad else 0


def cmd_status(a) -> int:
    run_dir = Path(a.run_dir)
    while True:
        f = run_dir / "status.md"
        print(f.read_text(encoding="utf-8") if f.exists() else "(no status yet)")
        if not a.watch or (run_dir / "summary.json").exists():
            return 0
        time.sleep(5)


def cmd_ui(a) -> int:
    from .ui import serve
    return serve(Path(a.config), Path(a.runs_dir), Path(a.repos_dir), a.port, not a.no_browser)


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap =argparse.ArgumentParser(prog="factory", description="Software factory: ticket in, tested change out.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run the factory on a repo with a problem statement")
    r.add_argument("--repo", required=True, help="git URL, path to a git repo, or a plain folder")
    r.add_argument("--problem", required=True, help="path to a file, or the text itself")
    r.add_argument("--config", default=str(ROOT / "factory.toml"))
    r.add_argument("--team")
    r.add_argument("--runs-dir", default=str(ROOT / "runs"))
    r.add_argument("--mode", choices=["interactive", "auto"],
                   help="requirements phase: interactive = answer the Manager's questions and approve the spec in "
                        "this terminal; auto = no person, the Manager assumes. Overrides [requirements] mode")
    r.add_argument("--deploy", action=argparse.BooleanOptionalAction, default=None,
                   help="turn the deploy phase on or off for this run (overrides [deploy] enabled)")
    r.add_argument("--max-minutes", type=int)
    r.set_defaults(fn=cmd_run)
    d = sub.add_parser("doctor", help="check the models are reachable and follow the JSON action protocol")
    d.add_argument("--config", default=str(ROOT / "factory.toml"))
    d.add_argument("--runs-dir", default=str(ROOT / "runs"))
    d.set_defaults(fn=cmd_doctor)
    s = sub.add_parser("status", help="show a run's status")
    s.add_argument("run_dir")
    s.add_argument("--watch", action="store_true")
    s.set_defaults(fn=cmd_status)
    u = sub.add_parser("ui", help="open the browser UI: repo link, clone or fork, problem statement, run")
    u.add_argument("--config", default=str(ROOT / "factory.toml"))
    u.add_argument("--runs-dir", default=str(ROOT / "runs"))
    u.add_argument("--repos-dir", default=str(ROOT / "repos"), help="where cloned/forked repos are kept")
    u.add_argument("--port", type=int, default=8765)
    u.add_argument("--no-browser", action="store_true", help="do not open the browser automatically")
    u.set_defaults(fn=cmd_ui)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
