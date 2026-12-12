"""Check stations: the harness. Everything here is a script, not an LLM call, so it costs no tokens.

Stations: secret-scan, rules, build, regression, tests-visible, tests-hidden (or tests).
Hidden tests live outside the workspace while the Builder works; they are copied in only for the
duration of a check run and then removed again, so the Builder can neither read nor edit them.
"""
from __future__ import annotations

import re
import shutil
import tomllib
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import gitops
from .intake import HIDDEN_DIR, VISIBLE_DIR, factory_test_command, failed_names, parse_counts
from .tools import run_shell, truncate


@dataclass
class Result:
    name: str
    ok: bool
    blocking: bool = True
    summary: str = ""
    details: str = ""
    passed: int | None = None
    total: int | None = None
    skipped: bool = False


SECRET_PATTERNS = [
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b")),
    ("API key (sk-)", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("hard-coded credential", re.compile(
        r"""(?i)\b(api[_-]?key|secret|token|passwd|password|client[_-]?secret)\b\s*[:=]\s*['"]([A-Za-z0-9_\-/+=.]{12,})['"]""")),
]
PLACEHOLDER = re.compile(r"(?i)<|your|example|changeme|xxx|placeholder|dummy|test|process\.env|os\.environ|getenv")


def _is_test_path(p: str) -> bool:
    return bool(re.search(r"(^|/)(tests?|__tests__|spec)/|\.(test|spec)\.|_test\.|(^|/)test_", p))


class Checker:
    def __init__(self, ws: Path, info: dict, cfg, rules: list[dict], stash: Path, log):
        self.ws, self.info, self.cfg, self.rules, self.stash, self.log = ws, info, cfg, rules, Path(stash), log
        self.timeout = cfg.get("command_timeout_sec")
        self.baseline: dict = {"ok": True, "passed": None, "total": None, "ran": False}

    # ---- setup ----------------------------------------------------------------------------------
    @staticmethod
    def load_rules(factory_rules: Path, ws: Path) -> list[dict]:
        rules: list[dict] = []
        for p in (factory_rules, ws / ".factory" / "rules.toml"):
            if p.exists():
                with open(p, "rb") as f:
                    rules += tomllib.load(f).get("rule", [])
        return rules

    def run_baseline(self) -> None:
        cmd = self.info.get("test_cmd")
        if not cmd:
            return
        code, out = run_shell(cmd, self.ws, self.timeout)
        counts = parse_counts(out)
        no_tests = bool(counts) and counts[1] == 0   # runner found nothing to run: not a failure
        self.baseline = {"ok": code == 0 or no_tests, "ran": True,
                         "passed": counts[0] if counts else None, "total": counts[1] if counts else None}
        self.log.event("baseline", **self.baseline)

    # ---- individual stations --------------------------------------------------------------------
    def secret_scan(self) -> Result:
        hits = []
        for f, ln, text in gitops.added_lines(self.ws):
            for label, rx in SECRET_PATTERNS:
                m = rx.search(text)
                if m and not PLACEHOLDER.search(m.group(0)):
                    hits.append(f"{f}:{ln} looks like a {label} (value masked)")
                    break
        if hits:
            return Result("secret-scan", False, summary=f"{len(hits)} possible secret(s)",
                          details="\n".join(hits[:10]) + "\nRemove them; read secrets from environment variables.")
        return Result("secret-scan", True, summary="clean")

    def rules_check(self) -> Result:
        files = gitops.changed_files(self.ws)
        added = gitops.added_lines(self.ws)
        blocks: list[str] = []
        warns: list[str] = []
        for r in self.rules:
            sev = blocks if r.get("severity", "block") == "block" else warns
            kind, rid = r.get("kind"), r.get("id", "?")
            try:
                if kind == "forbid_path":
                    rx, ex = re.compile(r["pattern"]), re.compile(r["except"]) if r.get("except") else None
                    for f in files:
                        if rx.search(f) and not (ex and ex.search(f)):
                            sev.append(f"[{rid}] {f}: {r.get('description', '')[:120]}")
                elif kind == "forbid_content":
                    rx = re.compile(r["pattern"])
                    pr = re.compile(r["paths"]) if r.get("paths") else None
                    for f, ln, text in added:
                        if (not pr or pr.search(f)) and rx.search(text):
                            sev.append(f"[{rid}] {f}:{ln}: {r.get('description', '')[:120]}")
                            break
                elif kind == "require_tests":
                    src = re.compile(r["source"])
                    changed_src = [f for f in files if src.search(f) and not _is_test_path(f)]
                    have_tests = any(_is_test_path(f) for f in files) or self._visible_has_tests()
                    if changed_src and not have_tests:
                        sev.append(f"[{rid}] source changed ({changed_src[0]}...) but no tests exist")
            except (re.error, KeyError) as e:
                warns.append(f"[{rid}] rule misconfigured: {e}")
        if blocks:
            return Result("rules", False, summary=f"{len(blocks)} rule violation(s)", details="\n".join(blocks + warns))
        return Result("rules", True, summary="ok" + (f", {len(warns)} warning(s)" if warns else ""),
                      details="\n".join(warns))

    def _visible_has_tests(self) -> bool:
        d = self.ws / VISIBLE_DIR
        return d.is_dir() and any(p.is_file() for p in d.rglob("*"))

    def build(self) -> Result:
        cmd = self.info.get("build_cmd")
        if not cmd:
            return Result("build", True, summary="no build step", skipped=True)
        code, out = run_shell(cmd, self.ws, self.timeout)
        return Result("build", code == 0, summary="ok" if code == 0 else "build failed",
                      details="" if code == 0 else truncate(out, 1500))

    def regression(self) -> Result:
        cmd = self.info.get("test_cmd")
        if not cmd:
            return Result("regression", True, summary="no existing test command", skipped=True)
        code, out = run_shell(cmd, self.ws, self.timeout)
        counts = parse_counts(out)
        if counts and counts[1] == 0:
            return Result("regression", True, summary="runner found no existing tests", skipped=True)
        p, t = (counts if counts else (None, None))
        ok = code == 0
        blocking = self.baseline["ok"]  # if the repo's own tests were already red, only warn
        summ = "ok" if ok else ("existing tests fail" if blocking else "existing tests fail (they failed before the run too)")
        return Result("regression", ok, blocking=blocking, summary=summ,
                      details="" if ok else truncate(out, 1800), passed=p, total=t)

    def _tests(self, which: str, blocking: bool) -> Result:
        name = f"tests-{which}"
        cmd = factory_test_command(self.info, which)
        d = self.ws / (VISIBLE_DIR if which == "visible" else HIDDEN_DIR)
        if not cmd or not d.is_dir() or not any(p.is_file() for p in d.rglob("*")):
            return Result(name, True, blocking=False, summary="no tests written", skipped=True)
        code, out = run_shell(cmd, self.ws, self.timeout)
        counts = parse_counts(out)
        p, t = (counts if counts else (1 if code == 0 else 0, 1))
        if code == 0:
            return Result(name, True, blocking, f"{p}/{t} passing", passed=p, total=t)
        if which == "hidden":  # never leak hidden test code: names and counts only
            names = failed_names(out)
            det = f"{t - p} of {t} hidden tests fail" + (": " + "; ".join(names) if names else "")
            det += "\nThe hidden tests check the stated requirement, including edge and error cases. Re-read the requirement."
        else:
            det = truncate(out, 1800)
        return Result(name, False, blocking, f"{p}/{t} passing", details=det, passed=p, total=t)

    # ---- orchestration --------------------------------------------------------------------------
    @contextmanager
    def _visible_out(self):
        """Temporarily move the visible factory tests away so build/regression see the original suite."""
        src, tmp = self.ws / VISIBLE_DIR, self.stash / "_visible_tmp"
        moved = src.is_dir()
        if moved:
            if tmp.exists():
                shutil.rmtree(tmp)
            shutil.move(str(src), str(tmp))
        try:
            yield
        finally:
            if moved:
                src.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(tmp), str(src))

    @contextmanager
    def hidden_in(self):
        src, dst = self.stash / "hidden", self.ws / HIDDEN_DIR
        present = src.is_dir()
        if present:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(src, dst)
        try:
            yield
        finally:
            if present and dst.exists():
                shutil.rmtree(dst, ignore_errors=True)

    def run_all(self, final: bool) -> list[Result]:
        res = [self.secret_scan(), self.rules_check()]
        with self._visible_out():
            res += [self.build(), self.regression()]
        res.append(self._tests("visible", blocking=final))
        with self.hidden_in():
            res.append(self._tests("hidden", blocking=final))
        for r in res:
            self.log.event("station", name=r.name, ok=r.ok, skipped=r.skipped, blocking=r.blocking,
                           summary=r.summary, passed=r.passed, total=r.total)
        return res

    @staticmethod
    def blocking_failures(results: list[Result]) -> list[Result]:
        return [r for r in results if r.blocking and not r.ok and not r.skipped]

    @staticmethod
    def test_counts(results: list[Result]) -> tuple[int, int]:
        picked = [r for r in results if r.name in ("tests-visible", "tests-hidden") and r.total is not None]
        if not picked:
            picked = [r for r in results if r.name == "regression" and r.total is not None]
        return sum(r.passed or 0 for r in picked), sum(r.total or 0 for r in picked)

    @staticmethod
    def feedback(results: list[Result], limit: int = 2600) -> str:
        parts = []
        for r in results:
            if r.skipped or r.ok and not r.details:
                continue
            if not r.ok:
                tag = "FAIL" if r.blocking else "FYI (not blocking yet)"
                parts.append(f"[{r.name}] {tag}: {r.summary}\n{r.details}".strip())
            elif r.details:
                parts.append(f"[{r.name}] warnings:\n{r.details}")
        return truncate("\n\n".join(parts), limit)
