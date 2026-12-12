"""Git plumbing. The factory always works in its own clone/copy on a fresh branch and never pushes
unless asked. Commits are the audit trail."""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

_IDENT = ["-c", "user.name=Software Factory", "-c", "user.email=factory@localhost"]
_COPY_IGNORE = shutil.ignore_patterns(".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".next")


def git(args: list[str], cwd: Path, check: bool = True) -> tuple[int, str]:
    p = subprocess.run(["git", *_IDENT, *args], cwd=str(cwd), capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    out = (p.stdout or "") + (p.stderr or "")
    if check and p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {out.strip()[:500]}")
    return p.returncode, out


def prepare_workspace(repo: str, dest: Path, run_id: str) -> str:
    """Clone a git URL / repo path (or copy a plain folder) into dest and branch. Returns branch name."""
    dest = Path(dest)
    is_url = re.match(r"^(https?://|git@|ssh://)", repo) is not None
    src = Path(repo)
    if not is_url and not src.exists():
        raise FileNotFoundError(f"repo not found: {repo}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if is_url or (src / ".git").exists():
        git(["clone", "--quiet", repo, str(dest)], dest.parent)
    else:  # plain folder: copy and snapshot it as the base commit
        shutil.copytree(src, dest, ignore=_COPY_IGNORE)
        git(["init", "--quiet"], dest)
        git(["add", "-A"], dest)
        git(["commit", "--quiet", "--allow-empty", "-m", "factory: base snapshot"], dest)
    branch = f"factory/{run_id}"
    git(["checkout", "--quiet", "-b", branch], dest)
    return branch


def stage_all(ws: Path) -> None:
    git(["add", "-A"], ws)


def commit_all(ws: Path, message: str) -> bool:
    stage_all(ws)
    code, out = git(["diff", "--cached", "--quiet"], ws, check=False)
    if code == 0:
        return False  # nothing to commit
    git(["commit", "--quiet", "-m", message], ws)
    return True


def discard_changes(ws: Path) -> None:
    git(["reset", "--quiet", "--hard", "HEAD"], ws)
    git(["clean", "-fdq"], ws)


def staged_diff(ws: Path, limit: int = 14000) -> str:
    stage_all(ws)
    _, out = git(["diff", "--cached", "--no-color", "-U2"], ws)
    return out if len(out) <= limit else out[:limit] + "\n...[diff truncated]"


def changed_files(ws: Path) -> list[str]:
    stage_all(ws)
    _, out = git(["diff", "--cached", "--name-only"], ws)
    return [x for x in out.splitlines() if x.strip()]


def added_lines(ws: Path) -> list[tuple[str, int, str]]:
    """(file, line number, text) for every added line in the staged diff."""
    stage_all(ws)
    _, out = git(["diff", "--cached", "--no-color", "-U0"], ws)
    res: list[tuple[str, int, str]] = []
    cur, ln = "", 0
    for line in out.splitlines():
        if line.startswith("+++ b/"):
            cur = line[6:]
        elif line.startswith("@@"):
            m = re.search(r"\+(\d+)", line)
            ln = int(m.group(1)) if m else 0
        elif line.startswith("+") and not line.startswith("+++"):
            res.append((cur, ln, line[1:]))
            ln += 1
    return res


def log_oneline(ws: Path) -> str:
    _, out = git(["log", "--oneline", "--no-decorate"], ws, check=False)
    return out.strip()
