"""Deploy phase. A plain script step: no model is involved.

It runs the command a person wrote in factory.toml [deploy], inside the workspace, then optionally
polls a health-check URL. Everything it prints goes to deploy.log in the run folder. The factory
never invents a deploy command, and by default ([deploy] enabled = false) this phase is skipped.
"""
from __future__ import annotations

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


def run_deploy(cfg: dict, ws: Path, log_path: Path, tests_passed: bool) -> DeployResult:
    if not cfg.get("enabled"):
        return DeployResult("skipped", "deploy is disabled in factory.toml ([deploy] enabled = false)")
    if cfg.get("only_if_tests_pass", True) and not tests_passed:
        return DeployResult("skipped", "the Test phase did not pass, so nothing was deployed")
    cmd = (cfg.get("command") or "").strip()
    if not cmd:
        return DeployResult("failed", "deploy is enabled but [deploy] command is empty")

    with open(log_path, "a", encoding="utf-8") as log:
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

        url = (cfg.get("healthcheck_url") or "").strip()
        if not url:
            return DeployResult("deployed", "deploy command succeeded (no health check configured)")
        deadline = time.time() + int(cfg.get("healthcheck_timeout_sec", 60))
        last = ""
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(url, timeout=5) as r:
                    if 200 <= r.status < 300:
                        log.write(f"health check {url}: HTTP {r.status}\n")
                        return DeployResult("deployed", f"deployed; health check {url} answered HTTP {r.status}")
                    last = f"HTTP {r.status}"
            except (urllib.error.URLError, OSError) as e:
                last = str(e)
            time.sleep(2)
        log.write(f"health check {url} failed: {last}\n")
        return DeployResult("failed", f"deploy command succeeded but health check {url} never passed ({last})")
