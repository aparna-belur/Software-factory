"""Tools an agent can call. Everything is confined to the workspace folder and gated by role.

Not a real sandbox: commands run as the current user. For stronger isolation run the whole factory
inside a container/VM/devlab box. API keys are stripped from the environment of agent commands.
"""
from __future__ import annotations

import fnmatch
import os
import re
import subprocess
from pathlib import Path

from .skills import Skills

IGNORE_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".next",
               ".pytest_cache", ".mypy_cache", ".idea", ".vscode"}

RUN_DENY = re.compile(
    r"\bgit\s+(push|remote|config|stash|checkout|reset|clean|branch|worktree|switch|restore)\b"
    r"|\b(sudo|shutdown|mkfs)\b|rm\s+-rf\s+(/|~|\.\.)|(curl|wget)[^|]*\|\s*(sh|bash)\b",
    re.I,
)
# common alternative argument names models use, mapped to the factory's own
_ARG_ALIASES = {"line_start": "start", "start_line": "start", "line_end": "end", "end_line": "end",
                "file": "path", "filepath": "path", "file_path": "path", "command": "cmd", "query": "pattern"}

# hidden from every command an agent runs (agents never get model or cloud credentials)
SECRET_ENV = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|^DATABRICKS_|CLIENT_ID", re.I)


class ToolError(Exception):
    pass


def truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = limit // 3
    return text[:head] + f"\n...[{len(text) - limit} chars cut]...\n" + text[-(limit - head):]


def clean_env() -> dict:
    env = {k: v for k, v in os.environ.items() if not SECRET_ENV.search(k)}
    env.update({"CI": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"})
    return env


def run_shell(cmd: str, cwd: Path, timeout: int) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, shell=True, cwd=str(cwd), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout, env=clean_env())
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"")
        out = out.decode("utf-8", "replace") if isinstance(out, bytes) else out
        return 124, f"{out}\n[timed out after {timeout}s]"


class Tools:
    def __init__(self, root: Path, role: str, cfg, skills: Skills, *, can_write: bool = False,
                 write_prefixes: list[str] | None = None, deny_write: tuple[str, ...] = (),
                 can_run: bool = False):
        self.root = Path(root).resolve()
        self.role = role
        self.cfg = cfg
        self.skills = skills
        self.can_write = can_write
        self.write_prefixes = write_prefixes
        self.deny_write = tuple(deny_write)
        self.can_run = can_run
        self.limit = cfg.get("observation_chars")

    # ---- docs shown to the model ----------------------------------------------------------------
    def docs(self) -> str:
        lines = [
            'Reply with EXACTLY ONE JSON object per turn: {"tool": "<name>", "args": {...}}',
            "Tools:",
            '  list_dir {"path": ".", "depth": 1}',
            '  read_file {"path": "...", "start": 1, "end": 200}',
            '  grep {"pattern": "regex", "path": ".", "glob": "*.py"}',
            '  load_skill {"name": "<skill>"}',
        ]
        if self.can_write:
            lines += [
                '  write_file {"path": "...", "content": "..."}  (or put the content in a ``` fenced block after the JSON)',
                '  replace_in_file {"path": "...", "old": "exact existing text", "new": "replacement"}',
            ]
        if self.can_run:
            lines.append('  run {"cmd": "shell command"}')
        lines.append('  finish {"result": ...}  (ends your session; result format is given in your instructions)')
        return "\n".join(lines)

    # ---- dispatch -------------------------------------------------------------------------------
    def call(self, name: str, args: dict) -> str:
        fn = getattr(self, f"t_{name}", None)
        if fn is None or name.startswith("_"):
            return f"ERROR: unknown tool '{name}'. Use one of the tools listed in your instructions."
        if not isinstance(args, dict):
            return "ERROR: args must be a JSON object"
        args = {_ARG_ALIASES.get(k, k): v for k, v in args.items()}
        try:
            return truncate(str(fn(**args)), self.limit)
        except ToolError as e:
            return f"ERROR: {e}"
        except TypeError as e:
            return f"ERROR: bad arguments for {name}: {e}"
        except OSError as e:
            return f"ERROR: {e}"

    # ---- helpers --------------------------------------------------------------------------------
    def _path(self, rel, write: bool = False) -> tuple[Path, str]:
        rel = str(rel or ".").replace("\\", "/")
        p = (self.root / rel).resolve()
        try:
            relp = p.relative_to(self.root).as_posix()
        except ValueError:
            raise ToolError("path escapes the workspace")
        if ".git" in relp.split("/"):
            raise ToolError(".git is off limits")
        if write:
            if not self.can_write:
                raise ToolError(f"role '{self.role}' cannot write files")
            if self.write_prefixes is not None and not any(
                    relp == x or relp.startswith(x + "/") for x in self.write_prefixes):
                raise ToolError("you may only write under: " + ", ".join(self.write_prefixes))
            if any(relp == d or relp.startswith(d + "/") for d in self.deny_write):
                raise ToolError("that path is protected: factory tests belong to the Tester, not the Builder")
        return p, relp

    # ---- tools ----------------------------------------------------------------------------------
    def t_list_dir(self, path=".", depth=1):
        base, _ = self._path(path)
        if not base.is_dir():
            raise ToolError("not a directory")
        depth = max(1, min(int(depth), 3))
        out: list[str] = []

        def walk(d: Path, level: int) -> None:
            for child in sorted(d.iterdir(), key=lambda c: (c.is_file(), c.name.lower())):
                if child.name in IGNORE_DIRS:
                    continue
                rel = child.relative_to(base).as_posix()
                out.append(rel + ("/" if child.is_dir() else ""))
                if len(out) >= 120:
                    return
                if child.is_dir() and level < depth:
                    walk(child, level + 1)

        walk(base, 1)
        return "\n".join(out) or "(empty)"

    def t_read_file(self, path, start=1, end=200):
        p, relp = self._path(path)
        if not p.is_file():
            raise ToolError(f"no such file: {relp}")
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(1, int(start))
        end = min(int(end), start + 399, len(lines))
        body = "\n".join(f"{i:>4}| {lines[i - 1]}" for i in range(start, end + 1))
        return f"{relp} (lines {start}-{end} of {len(lines)})\n{body}"

    def t_grep(self, pattern, path=".", glob=None):
        base, _ = self._path(path)
        try:
            rx = re.compile(pattern)
        except re.error:
            rx = re.compile(re.escape(pattern))
        hits: list[str] = []
        files = [base] if base.is_file() else (
            f for f in base.rglob("*") if f.is_file() and not (set(f.relative_to(self.root).parts) & IGNORE_DIRS))
        for f in files:
            if glob and not fnmatch.fnmatch(f.name, glob):
                continue
            try:
                if f.stat().st_size > 1_000_000:
                    continue
                for i, line in enumerate(f.read_text(encoding="utf-8", errors="strict").splitlines(), 1):
                    if rx.search(line):
                        hits.append(f"{f.relative_to(self.root).as_posix()}:{i}: {line.strip()[:200]}")
                        if len(hits) >= 40:
                            return "\n".join(hits) + "\n...[40 match limit]"
            except (UnicodeDecodeError, OSError):
                continue
        return "\n".join(hits) or "(no matches)"

    def t_write_file(self, path, content=None):
        if not isinstance(content, str):
            raise ToolError("content must be a string (or give it in a ``` fenced block after the JSON)")
        if len(content) > 400_000:
            raise ToolError("content too large")
        p, relp = self._path(path, write=True)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8", newline="\n")
        return f"wrote {len(content.splitlines())} lines to {relp}"

    def t_replace_in_file(self, path, old, new):
        p, relp = self._path(path, write=True)
        if not p.is_file():
            raise ToolError(f"no such file: {relp}")
        if not old:
            raise ToolError("'old' must not be empty")
        text = p.read_text(encoding="utf-8", errors="replace")
        n = text.count(old)
        if n != 1:
            raise ToolError(f"'old' must match exactly once, found {n} matches; add surrounding context")
        p.write_text(text.replace(old, new), encoding="utf-8", newline="\n")
        return f"edited {relp}"

    def t_run(self, cmd):
        if not self.can_run:
            raise ToolError(f"role '{self.role}' cannot run commands")
        if RUN_DENY.search(cmd):
            raise ToolError("that command is not allowed in the factory sandbox")
        code, out = run_shell(cmd, self.root, self.cfg.get("command_timeout_sec"))
        return f"exit code {code}\n{out}"

    def t_load_skill(self, name):
        info = self.skills.get(name)
        if not info:
            raise ToolError("unknown skill. Available: " + ", ".join(self.skills.names()))
        return info["body"]
