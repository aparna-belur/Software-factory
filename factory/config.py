"""Config loading (TOML). One model is enough to run; roles can override with fallbacks."""
from __future__ import annotations

import os
import tomllib
from pathlib import Path

# One role per job. Phases: requirements -> manager, design -> architect (+ tester writes the tests),
# develop -> builder + reviewer, test -> scripts (+ builder for fix rounds), deploy -> script.
ROLES = ("manager", "architect", "tester", "builder", "reviewer")

PHASES = ("requirements", "design", "develop", "test", "deploy")

DEFAULT_RUN = {
    "team": "factory-team",
    "max_attempts_per_task": 3,     # builder attempts per task before it is marked stuck
    "max_final_fix_rounds": 3,      # extra fix rounds if the final gate still fails
    "max_agent_steps": 30,          # tool-call turns per agent session
    "token_budget": 3_000_000,      # hard stop for the whole run (input + output tokens)
    "max_minutes": 0,               # wall-clock cap for the whole run, 0 = off
    "status_interval_sec": 120,
    "command_timeout_sec": 300,
    "observation_chars": 3000,      # max chars of any tool output shown to a model
    "history_keep_full": 6,         # newest messages kept in full; older ones are trimmed
    "llm_retries": 3,
    "llm_backoff_sec": 2,
    "llm_rate_limit_retries": 12,   # HTTP 429 waits per model before giving up on it (each waits as long as the server asks)
    "llm_rate_limit_max_wait_sec": 90,  # longest single wait for a rate limit
}

DEFAULT_REQUIREMENTS = {
    "mode": "interactive",          # interactive = a person answers in the terminal; auto = no person, use assumptions
    "max_rounds": 3,                # rounds of change requests the person may make at the approval step
    "max_questions": 3,             # questions in total, asked one at a time (each considers the earlier answers)
    "require_approval": True,       # interactive only: the person must approve the spec before automation starts
}

DEFAULT_DEPLOY = {
    "enabled": False,               # off by default; the factory never deploys unless told to
    "git_url": "",                  # push the finished branch here (https or ssh git URL); empty = no push
    "git_branch": "",               # branch name to create/update on the remote; empty = the factory/<run-id> branch
    "git_token_env": "",            # name of the env var (in .env) holding an https token; empty = machine credentials
    "git_username": "x-access-token",  # basic-auth user for the token (GitHub: x-access-token; Azure DevOps: any)
    "command": "",                  # run in the workspace, e.g. "docker compose up -d --build"
    "healthcheck_url": "",          # optional: polled until it answers 2xx
    "healthcheck_timeout_sec": 60,
    "timeout_sec": 600,
    "only_if_tests_pass": True,     # never deploy a run whose Test phase failed
}

DEFAULT_REPORTING = {
    "enabled": True,                # send heartbeats to Factory Floor when a token is available (see .env.example)
    "url": "https://factory-floor.therixai.com/v1/events",
    "interval_sec": 60,             # heartbeat period; the guide asks for one a minute
}


class Config:
    def __init__(self, data: dict, base_dir: Path):
        self.base_dir = Path(base_dir)
        self.run = {**DEFAULT_RUN, **data.get("run", {})}
        self.models: dict = data.get("models", {})
        for m in self.models.values():
            self._from_env(m)
        self.roles: dict = dict(data.get("roles", {}))
        self.requirements = {**DEFAULT_REQUIREMENTS, **data.get("requirements", {})}
        self.deploy = {**DEFAULT_DEPLOY, **data.get("deploy", {})}
        self.reporting = {**DEFAULT_REPORTING, **data.get("reporting", {})}
        self.databricks: dict = dict(data.get("databricks", {}))
        self.local_file: Path | None = None   # factory.local.toml, if one was merged in
        self.env_loaded: list[str] = []       # variable names read from .env (values are never kept here)
        self._validate()

    def _validate(self) -> None:
        if not self.models:
            raise ValueError("config: define at least one [models.<name>] table")
        for role in ROLES:
            # architect falls back to the manager's models, everything else to the first model
            names = self.roles.get(role) or (self.roles.get("manager") if role == "architect" else None) \
                or [next(iter(self.models))]
            if isinstance(names, str):
                names = [names]
            for n in names:
                if n not in self.models:
                    raise ValueError(f"config: role '{role}' uses unknown model '{n}'")
            self.roles[role] = list(names)
        for name, m in self.models.items():
            if m.get("provider") == "databricks" and not m.get("model"):
                raise ValueError(f"config: model '{name}' needs `model` = the Databricks serving endpoint name")
            if m.get("provider") == "databricks" and m.get("api", self.databricks.get("api", "serving")) \
                    not in ("serving", "gateway"):
                raise ValueError(f"config: model '{name}': api must be 'serving' or 'gateway'")
        if self.requirements["mode"] not in ("interactive", "auto"):
            raise ValueError("config: [requirements] mode must be 'interactive' or 'auto'")

    @staticmethod
    def _from_env(m: dict) -> None:
        """`base_url_env` / `model_env` name environment variables (usually set in .env) that supply the
        address and model id, so they need not be written in the committed config file."""
        for key in ("base_url", "model"):
            var = (m.get(f"{key}_env") or "").strip()
            if var and os.environ.get(var, "").strip():
                m[key] = os.environ[var].strip()

    def get(self, key: str):
        return self.run[key]

    def resolve(self, p: str) -> Path:
        """Resolve a path from the config file relative to the config file's folder."""
        path = Path(p)
        return path if path.is_absolute() else (self.base_dir / path)


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load_env_file(path: Path) -> list[str]:
    """Read KEY=value lines from a .env file into the environment. Variables already set win.
    Returns the names it set (never the values)."""
    names = []
    if not path.is_file():
        return names
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.removeprefix("export ").strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        if k and v and k not in os.environ:
            os.environ[k] = v
            names.append(k)
    return names


def load(path: str | Path) -> Config:
    """Read the config file, then merge factory.local.toml from the same folder if it exists.

    The local file is for secrets and personal settings (a Databricks token, your own workspace URL).
    A .env file in the same folder is read first (DATABRICKS_HOST, DATABRICKS_CLIENT_ID, ...).
    Both are listed in .gitignore so they never get committed or shared.
    """
    path = Path(path).resolve()
    env_names = load_env_file(path.parent / ".env")
    with open(path, "rb") as f:
        data = tomllib.load(f)
    local = path.with_name(path.stem + ".local.toml")
    if local.is_file():
        with open(local, "rb") as f:
            data = _merge(data, tomllib.load(f))
    cfg = Config(data, path.parent)
    cfg.local_file = local if local.is_file() else None
    cfg.env_loaded = env_names
    return cfg
