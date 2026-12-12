"""Intake: figure out what kind of repo this is and how to build/test it - deterministically, no LLM.

This is what lets one factory handle many problems: it detects the stack, picks the commands, and
writes a short repo summary that the agents read instead of exploring from scratch (saves tokens).
Detection is heuristic; the dry-run on a few sample repos is what validates it.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from .tools import IGNORE_DIRS

VISIBLE_DIR = "tests/factory_visible"
HIDDEN_DIR = "tests/factory_hidden"

_PY = f'"{sys.executable}"'


def _read(p: Path, limit: int = 20000) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace")[:limit]
    except OSError:
        return ""


def _uses_pytest(root: Path) -> bool:
    markers = [_read(root / f) for f in ("pytest.ini", "tox.ini", "pyproject.toml", "setup.cfg",
                                          "requirements.txt", "requirements-dev.txt")]
    if any("pytest" in m for m in markers) or (root / "conftest.py").exists():
        return True
    tests = root / "tests"
    if tests.is_dir():
        for f in list(tests.rglob("*.py"))[:20]:
            if "import pytest" in _read(f, 4000):
                return True
    return False


def detect(root: Path) -> dict:
    root = Path(root)
    info: dict = {"stacks": [], "test_cmd": None, "build_cmd": None, "lint_cmd": None,
                  "factory_test_cmd": None, "path_select": False, "test_hint": "", "notes": []}

    pkg = root / "package.json"
    if pkg.exists():
        info["stacks"].append("node")
        try:
            j = json.loads(_read(pkg))
        except json.JSONDecodeError:
            j = {}
        scripts = j.get("scripts", {}) or {}
        deps = {**(j.get("dependencies") or {}), **(j.get("devDependencies") or {})}
        info["node_deps"] = sorted(deps)[:40]
        for fw in ("next", "react", "vue", "vite", "express", "nestjs", "angular"):
            if fw in deps or f"@{fw}/core" in deps:
                info["stacks"].append(fw)
        test = scripts.get("test", "")
        if test and "no test specified" not in test:
            info["test_cmd"] = "npm test --silent"
        elif "jest" in deps or "vitest" in deps or "mocha" in deps:
            info["test_cmd"] = "npx jest" if "jest" in deps else ("npx vitest run" if "vitest" in deps else "npx mocha")
        else:
            info["test_cmd"] = "node --test"
        if "build" in scripts:
            info["build_cmd"] = "npm run build --silent"
        if "lint" in scripts:
            info["lint_cmd"] = "npm run lint --silent"
        if "jest" in deps:
            info["factory_test_cmd"], info["test_hint"] = "npx jest {path}", "jest: files named *.test.js / *.test.ts"
        elif "vitest" in deps:
            info["factory_test_cmd"], info["test_hint"] = "npx vitest run {path}", "vitest: files named *.test.ts / *.test.js"
        elif "mocha" in deps:
            info["factory_test_cmd"], info["test_hint"] = "npx mocha {path} --recursive", "mocha: files named *.test.js"
        else:
            info["factory_test_cmd"], info["test_hint"] = "node --test {path}", "node:test: files named *.test.js using require('node:test')"
        info["path_select"] = True

    py_markers = any((root / f).exists() for f in ("pyproject.toml", "requirements.txt", "setup.py", "setup.cfg", "pytest.ini", "tox.ini"))
    if py_markers or any(root.glob("*.py")) or (root / "src").is_dir() and any((root / "src").rglob("*.py")):
        info["stacks"].append("python")
        if info["test_cmd"] is None:
            if _uses_pytest(root):
                info["test_cmd"] = f"{_PY} -m pytest -q"
                info["factory_test_cmd"] = f"{_PY} -m pytest -q {{path}}"
                info["test_hint"] = "pytest: files named test_*.py"
            else:
                # `discover` alone only finds tests inside importable packages; start in tests/ when it exists
                start = " -s tests" if (root / "tests").is_dir() else ""
                info["test_cmd"] = f"{_PY} -m unittest discover{start}"
                info["factory_test_cmd"] = f"{_PY} -m unittest discover -s {{path}}"
                info["test_hint"] = "unittest: files named test_*.py containing unittest.TestCase classes"
            info["path_select"] = True
        if "ruff" in _read(root / "pyproject.toml") or (root / "ruff.toml").exists():
            info["lint_cmd"] = f"{_PY} -m ruff check ."

    if (root / "pom.xml").exists():
        info["stacks"].append("java-maven")
        info["test_cmd"] = info["test_cmd"] or "mvn -q test"
        info["build_cmd"] = info["build_cmd"] or "mvn -q -DskipTests package"
        info["test_hint"] = info["test_hint"] or "JUnit under src/test/java"
    elif any((root / f).exists() for f in ("build.gradle", "build.gradle.kts")):
        info["stacks"].append("java-gradle")
        wrapper = "gradlew.bat" if sys.platform == "win32" else "./gradlew"
        info["test_cmd"] = info["test_cmd"] or f"{wrapper} test -q"
        info["test_hint"] = info["test_hint"] or "JUnit under src/test/java"
    if (root / "go.mod").exists():
        info["stacks"].append("go")
        info["test_cmd"] = info["test_cmd"] or "go test ./..."
        info["build_cmd"] = info["build_cmd"] or "go build ./..."
        info["test_hint"] = info["test_hint"] or "go test: files named *_test.go in the package under test"
    if any(root.glob("*.sln")) or any(root.glob("*.csproj")):
        info["stacks"].append("dotnet")
        info["test_cmd"] = info["test_cmd"] or "dotnet test"
        info["test_hint"] = info["test_hint"] or "xUnit/NUnit test project"

    if not info["stacks"]:
        info["stacks"].append("unknown")
        info["notes"].append("No known stack detected: the Tester and Builder must infer how to run code; checks are limited.")
    if info["test_cmd"] and not info["factory_test_cmd"]:
        info["factory_test_cmd"] = info["test_cmd"]   # cannot select a path: run the whole suite
        info["notes"].append("Stack cannot select a test path: factory tests run as part of the full suite.")
    return info


def _tree(root: Path, limit: int = 90) -> str:
    out: list[str] = []

    def walk(d: Path, depth: int) -> None:
        for c in sorted(d.iterdir(), key=lambda x: (x.is_file(), x.name.lower())):
            if c.name in IGNORE_DIRS or c.name.startswith(".") and c.name not in (".github", ".opencode", ".claude"):
                continue
            out.append("  " * depth + c.name + ("/" if c.is_dir() else ""))
            if len(out) >= limit:
                return
            if c.is_dir() and depth < 2:
                walk(c, depth + 1)

    walk(root, 0)
    return "\n".join(out)


def summarize(root: Path, info: dict) -> str:
    root = Path(root)
    parts = [f"STACK: {', '.join(info['stacks'])}",
             f"test command: {info['test_cmd'] or '(none detected)'}",
             f"build command: {info['build_cmd'] or '(none)'}",
             f"lint command: {info['lint_cmd'] or '(none)'}"]
    if info.get("node_deps"):
        parts.append("node deps: " + ", ".join(info["node_deps"]))
    for n in info["notes"]:
        parts.append("NOTE: " + n)
    parts.append("\nFILES:\n" + _tree(root))
    for name in ("AGENTS.md", "CLAUDE.md", "README.md"):
        f = root / name
        if f.exists():
            body = "\n".join(_read(f, 6000).splitlines()[:40 if name == "README.md" else 60])
            parts.append(f"\n--- {name} (head) ---\n{body}")
    return "\n".join(parts)


def repo_instructions(root: Path) -> str:
    """The repo's own agent instructions (AGENTS.md / CLAUDE.md), injected into every prompt, capped."""
    for name in ("AGENTS.md", "CLAUDE.md"):
        f = Path(root) / name
        if f.exists():
            return _read(f, 4000)
    return ""


def factory_test_command(info: dict, which: str) -> str | None:
    tmpl = info.get("factory_test_cmd")
    if not tmpl:
        return None
    path = VISIBLE_DIR if which == "visible" else HIDDEN_DIR
    return tmpl.replace("{path}", path)


# parse "3 passed, 1 failed" style outputs from the common runners ----------------------------------
def parse_counts(out: str) -> tuple[int, int] | None:
    """Return (passed, total) or None when the output format is not recognised."""
    m = re.search(r"^Ran (\d+) tests?", out, re.M)                      # unittest
    if m:
        total = int(m.group(1))
        f = re.search(r"FAILED \(([^)]*)\)", out)
        bad = sum(int(n) for n in re.findall(r"(?:failures|errors)=(\d+)", f.group(1))) if f else 0
        return max(total - bad, 0), total
    m = re.search(r"^# pass (\d+)", out, re.M)                          # node --test
    if m:
        p = int(m.group(1))
        f = re.search(r"^# fail (\d+)", out, re.M)
        return p, p + (int(f.group(1)) if f else 0)
    m = re.search(r"^Tests:\s+(.*)$", out, re.M)                        # jest
    if m:
        d = {k: int(v) for v, k in re.findall(r"(\d+) (failed|passed|total)", m.group(1))}
        if "total" in d:
            return d.get("passed", 0), d["total"]
    last = None
    for line in out.splitlines():                                       # pytest summary line
        if re.search(r"\d+ (passed|failed|error)", line) and re.search(r"\bin [\d.]+s", line):
            last = line
    if last:
        d = {k: int(v) for v, k in re.findall(r"(\d+) (passed|failed|errors?)", last)}
        passed = d.get("passed", 0)
        failed = d.get("failed", 0) + d.get("error", 0) + d.get("errors", 0)
        return passed, passed + failed
    return None


def failed_names(out: str, limit: int = 12) -> list[str]:
    names: list[str] = []
    for rx in (r"^(?:FAIL|ERROR): (\S+ \([^)]+\))", r"^FAILED (\S+)", r"^ERROR (\S+)", r"^not ok \d+ - (.+)$", r"^\s*● (.+)$"):
        for m in re.finditer(rx, out, re.M):
            n = m.group(1).strip()
            if n not in names:
                names.append(n)
    return names[:limit]
