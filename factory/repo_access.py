"""Get a repo onto this machine for the UI: clone it, or fork it on GitHub and clone the fork.

Credentials are never written to disk, to a URL, or to a log. A token is handed to git through
environment variables for one command and to GitHub in one request header. Output is scrubbed
before it is shown.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

GITHUB_API = "https://api.github.com"
TOKEN_ENV_VARS = ("GITHUB_TOKEN", "GH_TOKEN")

_AUTH_HINTS = ("authentication failed", "could not read username", "could not read password",
               "terminal prompts disabled", "repository not found", "permission denied",
               "access denied", "invalid credentials", "returned error: 401", "returned error: 403",
               "http basic: access denied")


class RepoError(Exception):
    """The repo could not be fetched and a different token would not help."""


class NeedsCredentials(Exception):
    """The repo (or the fork call) needs a token the user has not given, or the one given was refused."""

    def __init__(self, message: str, host: str = ""):
        super().__init__(message)
        self.host = host


@dataclass
class Credentials:
    token: str
    username: str = ""


@dataclass
class RepoResult:
    path: Path
    source_url: str          # the link the user gave
    action: str              # "clone" or "fork"
    reused: bool = False     # an earlier copy was already on disk
    fork_name: str = ""      # owner/name of the fork on GitHub, when action == "fork"

    def describe(self) -> str:
        if self.action == "fork":
            return f"Forked to {self.fork_name} and cloned" + (" (reused your earlier copy)" if self.reused else "")
        return "Cloned" + (" (reused your earlier copy)" if self.reused else "")


# ------------------------------------------------------------------ helpers
def validate_url(url: str) -> str:
    """Accept an http(s) or ssh repo link. Anything else (options, local paths, odd git transports) is refused."""
    url = (url or "").strip()
    if not url:
        raise RepoError("Paste the link to the repository.")
    if len(url) > 500 or re.search(r"\s", url):
        raise RepoError("That does not look like a repository link.")
    if not re.match(r"^(https?://|ssh://|git@)[^\s/]", url):
        raise RepoError("Use a link that starts with https:// (or git@ / ssh://).")
    return url


def parse_github(url: str) -> tuple[str, str] | None:
    """(owner, repo) for a github.com link, else None."""
    m = re.match(r"^(?:https?://(?:[^@/]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)"
                 r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$", url.strip())
    return (m.group(1), m.group(2)) if m else None


def host_of(url: str) -> str:
    if url.startswith("git@"):
        return url[4:].split(":", 1)[0]
    return urlparse(url).hostname or ""


def env_credentials() -> Credentials | None:
    for name in TOKEN_ENV_VARS:
        if os.environ.get(name):
            return Credentials(os.environ[name])
    return None


def _repo_dir_name(url: str) -> str:
    gh = parse_github(url)
    if gh:
        raw = f"{gh[0]}__{gh[1]}"
    else:
        tail = re.split(r"[/:]", url.rstrip("/").removesuffix(".git"))
        raw = "__".join(p for p in tail[-2:] if p) or "repo"
    return re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip(".-") or "repo"


def _basic_header(url: str, creds: Credentials) -> str:
    user = creds.username or ("x-access-token" if host_of(url) == "github.com" else "oauth2")
    return "Authorization: Basic " + base64.b64encode(f"{user}:{creds.token}".encode()).decode()


def _scrub(text: str, creds: Credentials | None) -> str:
    if creds and creds.token:
        header = _basic_header("", creds)
        for secret in (header.split(" ", 2)[2], creds.token):
            text = text.replace(secret, "***")
    return re.sub(r"(https?://)[^/@\s]+@", r"\1***@", text)


def _git(args: list[str], cwd: Path, url: str = "", creds: Credentials | None = None,
         timeout: int = 900) -> tuple[int, str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    if creds and creds.token and url.startswith(("http://", "https://")):
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.extraheader",
                   GIT_CONFIG_VALUE_0=_basic_header(url, creds))
    try:
        p = subprocess.run(["git", *args], cwd=str(cwd), env=env, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
    except FileNotFoundError:
        raise RepoError("git is not installed or not on PATH.")
    except subprocess.TimeoutExpired:
        raise RepoError("git took too long and was stopped.")
    return p.returncode, _scrub((p.stdout or "") + (p.stderr or ""), creds)


def _looks_like_auth_failure(output: str) -> bool:
    low = output.lower()
    return any(h in low for h in _AUTH_HINTS)


def _origin(dest: Path) -> str:
    code, out = _git(["remote", "get-url", "origin"], dest)
    return out.strip() if code == 0 else ""


def _same_repo(a: str, b: str) -> bool:
    norm = lambda u: u.strip().rstrip("/").removesuffix(".git").lower()
    return norm(a) == norm(b)


def _pick_dest(root: Path, name: str, url: str) -> tuple[Path, bool]:
    """A folder under root for this repo. An existing clone of the same link is reused; otherwise never overwrite."""
    for i in range(1, 100):
        dest = root / (name if i == 1 else f"{name}-{i}")
        if not dest.exists():
            return dest, False
        if (dest / ".git").exists() and _same_repo(_origin(dest), url):
            return dest, True
    raise RepoError(f"Too many folders named {name} in {root}.")


# ------------------------------------------------------------------ clone
def _clone_into(url: str, dest: Path, creds: Credentials | None) -> None:
    code, out = _git(["clone", "--quiet", "--", url, str(dest)], dest.parent, url, creds)
    if code != 0:
        if _looks_like_auth_failure(out):
            raise NeedsCredentials(out.strip()[-300:], host_of(url))
        raise RepoError(out.strip()[-400:] or "git clone failed.")


def clone(url: str, dest_root: Path, creds: Credentials | None = None) -> RepoResult:
    """Clone url under dest_root. Tries without a token first, then with the given (or environment) token."""
    url = validate_url(url)
    dest_root = Path(dest_root)
    dest_root.mkdir(parents=True, exist_ok=True)
    dest, reused = _pick_dest(dest_root, _repo_dir_name(url), url)
    if reused:
        return RepoResult(dest, url, "clone", reused=True)
    try:
        _clone_into(url, dest, None)
    except NeedsCredentials as first:
        use = creds or env_credentials()
        if not use:
            raise NeedsCredentials("This repository needs you to sign in (it may be private).", first.host)
        try:
            _clone_into(url, dest, use)
        except NeedsCredentials:
            raise NeedsCredentials("The token was not accepted for this repository. "
                                   "Check it has access to the repo and has not expired.", first.host)
    return RepoResult(dest, url, "clone")


# ------------------------------------------------------------------ fork
def _api(method: str, path: str, token: str, api_base: str, timeout: int = 30) -> tuple[int, dict]:
    req = urllib.request.Request(api_base.rstrip("/") + path, method=method, data=b"{}" if method == "POST" else None,
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                                          "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "software-factory",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode("utf-8") or "{}")
        except ValueError:
            body = {}
        return e.code, body
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise RepoError(f"Could not reach GitHub: {getattr(e, 'reason', e)}")


def fork(url: str, dest_root: Path, creds: Credentials | None = None, *, api_base: str = GITHUB_API,
         wait_sec: int = 60, sleep=time.sleep) -> RepoResult:
    """Fork a GitHub repo into the token owner's account, then clone the fork."""
    url = validate_url(url)
    gh = parse_github(url)
    if not gh:
        raise RepoError("Forking works for github.com repositories only. Choose Clone for this link.")
    use = creds or env_credentials()
    if not use or not use.token:
        raise NeedsCredentials("Forking needs a GitHub token to create the fork in your account.", "github.com")
    owner, name = gh
    status, body = _api("POST", f"/repos/{owner}/{name}/forks", use.token, api_base)
    if status == 401:
        raise NeedsCredentials("GitHub did not accept that token. Check it is correct and has not expired.", "github.com")
    if status == 403:
        raise NeedsCredentials("GitHub refused to create the fork with this token. It must be allowed to create "
                               "repositories/forks (a classic token with the 'repo' scope works).", "github.com")
    if status == 404:
        raise RepoError("GitHub could not find that repository, or this token cannot see it.")
    if status not in (200, 201, 202):
        raise RepoError(f"GitHub could not create the fork: {body.get('message', 'HTTP ' + str(status))}")
    full = body.get("full_name") or ""
    clone_url = body.get("clone_url") or ""
    if not full or not clone_url:
        raise RepoError("GitHub's answer did not say where the fork is.")
    deadline = time.time() + wait_sec  # forking is asynchronous: wait until the fork exists
    while True:
        st, _ = _api("GET", f"/repos/{full}", use.token, api_base)
        if st == 200:
            break
        if time.time() >= deadline:
            raise RepoError(f"The fork {full} was requested but is not ready yet. Try again in a minute.")
        sleep(2)
    dest_root = Path(dest_root)
    dest_root.mkdir(parents=True, exist_ok=True)
    dest, reused = _pick_dest(dest_root, _repo_dir_name(f"https://github.com/{full}"), clone_url)
    if not reused:
        try:
            _clone_into(clone_url, dest, use)
        except NeedsCredentials:
            raise NeedsCredentials("The fork was created but this token cannot read it.", "github.com")
        _git(["remote", "add", "upstream", url], dest)
    return RepoResult(dest, url, "fork", reused=reused, fork_name=full)


def get_repo(url: str, action: str, dest_root: Path, creds: Credentials | None = None, **kw) -> RepoResult:
    if action == "fork":
        return fork(url, dest_root, creds, **kw)
    if action == "clone":
        return clone(url, dest_root, creds)
    raise RepoError("Choose Clone or Fork.")
