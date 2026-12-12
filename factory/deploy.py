"""Deploy phase. A plain script step: no model is involved.

Two things can happen, in this order, both configured by a person in factory.toml [deploy]:

  1. PUSH      git_url set: the finished branch is pushed to that git repository
               (git push <git_url> HEAD:refs/heads/<git_branch>). Never forced.
  2. COMMAND   command set: it runs in the workspace, then an optional health check is polled.

Everything it prints goes to deploy.log in the run folder. The factory never invents a deploy command
or a push target, and by default ([deploy] enabled = false) this phase is skipped. Nothing is pushed
unless the Test phase passed (only_if_tests_pass).

Credentials: for an https git_url put a token in an environment variable (.env) and name it in
git_token_env. It is sent as an HTTP header through git's environment, so it is never in the command
line, the URL, deploy.log or the report. For ssh URLs the machine's own ssh key is used.
"""
from __future__ import annotations

import base64
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path


@dataclass
class DeployResult:
    status: str          # "skipped", "deployed", "failed"
    detail: str


_URL_CREDS = re.compile(r"(://)[^/@\s]+@")


def redact(text: str, secrets: tuple[str, ...] = ()) -> str:
    """Hide credentials embedded in a URL (https://user:token@host/...) and any known secret values."""
    text = _URL_CREDS.sub(r"\1***@", text)
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return text


def _push_env(cfg: dict, url: str) -> tuple[dict, tuple[str, ...]]:
    """Environment for git push. Adds the token header (https only) and stops git from prompting."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    secrets: list[str] = []
    token_var = (cfg.get("git_token_env") or "").strip()
    if token_var:
        token = os.environ.get(token_var, "")
        if not token:
            raise ValueError(f"[deploy] git_token_env = \"{token_var}\" but that variable is not set (put it in .env)")
        if url.lower().startswith(("http://", "https://")):
            user = (cfg.get("git_username") or "x-access-token").strip()
            basic = base64.b64encode(f"{user}:{token}".encode()).decode()
            env.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader",
                        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}"})
            secrets += [token, basic]
    return env, tuple(secrets)


def push_branch(cfg: dict, ws: Path, branch: str, log) -> DeployResult | None:
    """Push the workspace's HEAD to cfg['git_url']. Returns a DeployResult on failure, None on success."""
    url = (cfg.get("git_url") or "").strip()
    target = (cfg.get("git_branch") or "").strip() or branch
    if not target:
        return DeployResult("failed", "no branch to push: set [deploy] git_branch")
    shown = redact(url)
    log.write(f"$ git push {shown} HEAD:refs/heads/{target}\n")
    try:
        env, secrets = _push_env(cfg, url)
    except ValueError as e:
        log.write(f"{e}\n")
        return DeployResult("failed", str(e))
    try:
        p = subprocess.run(["git", "push", url, f"HEAD:refs/heads/{target}"], cwd=str(ws), env=env,
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=int(cfg.get("timeout_sec", 600)))
    except subprocess.TimeoutExpired:
        log.write("git push timed out\n")
        return DeployResult("failed", f"git push timed out after {cfg.get('timeout_sec')}s")
    out = redact((p.stdout or "") + (p.stderr or ""), secrets)
    log.write(out + f"\nexit code {p.returncode}\n")
    if p.returncode != 0:
        tail = out.strip().splitlines()[-4:]
        return DeployResult("failed", f"git push to {shown} ({target}) failed: " + " | ".join(tail))
    return None


def run_deploy(cfg: dict, ws: Path, log_path: Path, tests_passed: bool, branch: str = "") -> DeployResult:
    if not cfg.get("enabled"):
        return DeployResult("skipped", "deploy is disabled in factory.toml ([deploy] enabled = false)")
    if cfg.get("only_if_tests_pass", True) and not tests_passed:
        return DeployResult("skipped", "the Test phase did not pass, so nothing was deployed")
    cmd = (cfg.get("command") or "").strip()
    git_url = (cfg.get("git_url") or "").strip()
    if not cmd and not git_url:
        return DeployResult("failed", "deploy is enabled but neither [deploy] git_url nor [deploy] command is set")

    done: list[str] = []
    with open(log_path, "a", encoding="utf-8") as log:
        if git_url:
            failed = push_branch(cfg, ws, branch, log)
            if failed:
                return failed
            done.append(f"pushed to {redact(git_url)} as {(cfg.get('git_branch') or '').strip() or branch}")
        if not cmd:
            return DeployResult("deployed", "; ".join(done))

        log.write(f"$ {cmd}\n")
        try:
            # The command was written by a person in the config, so it gets the normal environment
            # (it may need registry or cloud credentials). Agent commands never get these.
            p = subprocess.run(cmd, shell=True, cwd=str(ws), capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=int(cfg.get("timeout_sec", 600)))
        except subprocess.TimeoutExpired:
            log.write("timed out\n")
            return DeployResult("failed", f"deploy command timed out after {cfg.get('timeout_sec')}s")
        log.write((p.stdout or "") + (p.stderr or "") + f"\nexit code {p.returncode}\n")
        if p.returncode != 0:
            tail = ((p.stdout or "") + (p.stderr or "")).strip().splitlines()[-5:]
            return DeployResult("failed", f"deploy command exited with {p.returncode}: " + " | ".join(tail))
        done.append("deploy command succeeded")

        url = (cfg.get("healthcheck_url") or "").strip()
        if not url:
            return DeployResult("deployed", "; ".join(done) + " (no health check configured)")
        deadline = time.time() + int(cfg.get("healthcheck_timeout_sec", 60))
        last = ""
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(url, timeout=5) as r:
                    if 200 <= r.status < 300:
                        log.write(f"health check {url}: HTTP {r.status}\n")
                        return DeployResult("deployed", "; ".join(done) + f"; health check {url} answered HTTP {r.status}")
                    last = f"HTTP {r.status}"
            except (urllib.error.URLError, OSError) as e:
                last = str(e)
            time.sleep(2)
        log.write(f"health check {url} failed: {last}\n")
        return DeployResult("failed", "; ".join(done) + f", but health check {url} never passed ({last})")
