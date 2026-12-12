"""Model client. Talks to any OpenAI-compatible /chat/completions endpoint (Ollama, LM Studio,
OpenRouter, Groq, vLLM ...) using only the standard library.

Databricks (provider = "databricks") is the same protocol; the client builds the address and token:
  api = "gateway"  ->  <gateway_url, default https://<host>/ai-gateway>/mlflow/v1/chat/completions
  api = "serving"  ->  https://<host>/serving-endpoints/chat/completions          (model = endpoint name)
  auth = "oauth"   ->  service principal: DATABRICKS_CLIENT_ID + DATABRICKS_CLIENT_SECRET are exchanged at
                       https://<host>/oidc/v1/token for a short-lived token, cached and renewed before it expires
  auth = "token"   ->  a personal access token from DATABRICKS_TOKEN

Per role: a list of model names (primary first, then fallbacks). Rate limits and server errors are
retried with backoff; hard failures move on to the next model. A `scripted` provider replays canned
replies from a JSON file so the whole pipeline can be tested without any model.
"""
from __future__ import annotations

import json
import os
import re
import socket
import time
import urllib.error
import urllib.request
from pathlib import Path

from .config import Config
from .runlog import RunLog


class BudgetExceeded(Exception):
    pass


class LLMError(Exception):
    pass


class _Transient(Exception):
    pass


class _Fatal(Exception):
    pass


class _RateLimited(_Transient):
    """HTTP 429. `wait` is how long the server says to wait (seconds), 0 if it did not say."""

    def __init__(self, msg: str, wait: float = 0.0):
        super().__init__(msg)
        self.wait = wait


_THINK = re.compile(r"<think>.*?</think>", re.S)


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def _reasoning_text(msg: dict) -> str:
    """The model's thinking, from whichever field the provider uses (reasoning_content, reasoning, or parts)."""
    out = []
    for key in ("reasoning_content", "reasoning"):
        v = msg.get(key)
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, list):
            out += [p.get("text", "") for p in v if isinstance(p, dict)]
    if isinstance(msg.get("content"), list):
        for p in msg["content"]:
            if isinstance(p, dict) and p.get("type") == "reasoning":
                out += [x.get("text", "") for x in (p.get("summary") or []) if isinstance(x, dict)]
    return "\n".join(x for x in out if x)


def _from_tool_calls(msg: dict) -> str:
    """Turn a native tool call into the factory's own action text: {"tool": name, "args": {...}}.

    The factory describes its tools in the prompt and expects a JSON object back as text. Models trained
    for native function calling sometimes put that request in message.tool_calls instead (with empty
    content); the request is the same, so it is translated rather than treated as an empty reply.
    """
    calls = msg.get("tool_calls") or []
    if not calls and isinstance(msg.get("function_call"), dict):
        calls = [{"function": msg["function_call"]}]
    for c in calls:
        fn = (c or {}).get("function") or {}
        name = fn.get("name")
        if not name:
            continue
        raw = fn.get("arguments") or {}
        if isinstance(raw, str):
            try:
                raw = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError:
                raw = {"raw": raw}
        args = raw.get("args", raw) if isinstance(raw, dict) and set(raw) <= {"args"} else raw
        return json.dumps({"tool": name.split(".")[-1], "args": args if isinstance(args, dict) else {"value": args}})
    return ""


_WAIT_UNITS = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}


def _rate_limited(msg: str, retry_after: str | None) -> Exception:
    """Build the error for an HTTP 429: how long to wait, or a hard failure if waiting cannot help."""
    if re.search(r"per day|\((?:TPD|RPD)\)|daily", msg, re.I):
        # a daily quota does not come back within minutes: fail now so the run can stop or use a fallback model
        return _Fatal(f"daily quota used up for this model: {msg[:260]}")
    m = re.search(r"Limit (\d+), Used \d+, Requested (\d+)", msg)
    if m and int(m.group(2)) > int(m.group(1)):   # one request bigger than the per-minute allowance
        return _Fatal(f"{msg[:200]}  (a single request is larger than the per-minute limit: waiting cannot help)")
    wait = 0.0
    try:
        wait = float(retry_after) if retry_after else 0.0
    except ValueError:
        pass
    if not wait:
        t = re.search(r"try again in\s+((?:\d+(?:\.\d+)?(?:ms|h|m|s))+)", msg)   # e.g. 18.1s, 2m10.5s, 250ms
        if t:
            wait = sum(float(n) * _WAIT_UNITS[u] for n, u in re.findall(r"(\d+(?:\.\d+)?)(ms|h|m|s)", t.group(1)))
    return _RateLimited(msg, wait)


def _https(url: str) -> str:
    url = url.strip()
    return url if url.startswith(("http://", "https://")) else "https://" + url


class LLM:
    def __init__(self, cfg: Config, log: RunLog):
        self.cfg = cfg
        self.log = log
        self._scripts: dict[str, dict[str, list]] = {}
        self._oauth: dict[str, tuple[str, float]] = {}   # host -> (access token, expiry time)

    # ---- public -----------------------------------------------------------------------------
    def chat(self, role: str, messages: list[dict]) -> str:
        if self.log.total_tokens() > self.cfg.get("token_budget"):
            raise BudgetExceeded(f"token budget {self.cfg.get('token_budget')} exceeded")
        errors: list[str] = []
        max_limited = self.cfg.get("llm_rate_limit_retries")
        for name in self.cfg.roles[role]:
            m = self.cfg.models[name]
            attempt = limited = 0
            while attempt <= self.cfg.get("llm_retries"):
                t0 = time.time()
                try:
                    text, tin, tout = self._call(name, m, role, messages)
                except _RateLimited as e:
                    # Not a failure of the model: it just wants us to slow down. Wait as long as it asks
                    # and stay on this model (switching would change who answers mid-session).
                    limited += 1
                    cap = self.cfg.get("llm_rate_limit_max_wait_sec")
                    if e.wait > cap:
                        errors.append(f"{name}: would have to wait {e.wait:.0f}s (more than {cap}s): {e}")
                        self.log.event("llm_fail", role=role, model=name, error=f"rate limit wait {e.wait:.0f}s: {str(e)[:240]}")
                        break
                    if limited > max_limited:
                        errors.append(f"{name}: still rate limited after {max_limited} waits: {e}")
                        self.log.event("llm_fail", role=role, model=name, error=str(e)[:300])
                        break
                    wait = min(max(e.wait + 1, self.cfg.get("llm_backoff_sec")), cap)
                    self.log.event("llm_rate_limited", role=role, model=name, wait_sec=round(wait, 1),
                                   n=limited, error=str(e)[:200])
                    time.sleep(wait)
                    continue
                except _Transient as e:
                    errors.append(f"{name}: {e}")
                    self.log.event("llm_retry", role=role, model=name, attempt=attempt, error=str(e)[:300])
                    time.sleep(min(self.cfg.get("llm_backoff_sec") * (2 ** attempt), 30))
                    attempt += 1
                    continue
                except _Fatal as e:
                    errors.append(f"{name}: {e}")
                    self.log.event("llm_fail", role=role, model=name, error=str(e)[:300])
                    break  # try the next model
                text = _THINK.sub("", text).strip()
                cost = tin * m.get("price_in", 0.0) / 1e6 + tout * m.get("price_out", 0.0) / 1e6
                self.log.add_usage(role, name, tin, tout, cost, int((time.time() - t0) * 1000),
                                   provider=m.get("provider", "openai_compat"), model_id=m.get("model", name),
                                   price_in=m.get("price_in", 0.0), price_out=m.get("price_out", 0.0))
                return text
        raise LLMError(f"all models failed for role '{role}': " + "; ".join(errors[-4:]))

    def probe(self, name: str) -> tuple[str, int, int, float]:
        """Used by `doctor`: one tiny call to a named model. Returns (text, tin, tout, seconds)."""
        m = self.cfg.models[name]
        msgs = [
            {"role": "system", "content": "Reply with exactly one JSON object and nothing else."},
            {"role": "user", "content": 'Call the tool list_dir on path ".". Format: {"tool":"list_dir","args":{"path":"."}}'},
        ]
        t0 = time.time()
        try:
            text, tin, tout = self._call(name, m, "probe", msgs)
        except (_Transient, _Fatal) as e:
            raise LLMError(str(e))
        return _THINK.sub("", text).strip(), tin, tout, time.time() - t0

    # ---- providers --------------------------------------------------------------------------
    def _call(self, name: str, m: dict, role: str, messages: list[dict]) -> tuple[str, int, int]:
        provider = m.get("provider", "openai_compat")
        if provider == "scripted":
            return self._call_scripted(name, m, role, messages)
        if provider == "openai_compat":
            return self._call_http(m, messages)
        if provider == "databricks":
            try:
                return self._call_http(self.databricks_model(m), messages)
            except _Fatal as e:
                if "HTTP 401" not in str(e) or not self._oauth:
                    raise
                self._oauth.clear()   # token rejected: fetch a fresh one and try once more
                return self._call_http(self.databricks_model(m), messages)
        raise _Fatal(f"unknown provider '{provider}'")

    def databricks_model(self, m: dict) -> dict:
        """Turn a provider = "databricks" model block into a plain OpenAI-compatible one."""
        db = self.cfg.databricks
        out = dict(m)
        host = m.get("host") or db.get("host") or os.environ.get(db.get("host_env", "DATABRICKS_HOST"), "")
        host = _https(host).rstrip("/") if host else ""
        if not m.get("base_url"):
            api = m.get("api", db.get("api", "gateway"))
            if api == "gateway":
                url = m.get("gateway_url") or db.get("gateway_url") or os.environ.get("DATABRICKS_GATEWAY_URL", "")
                if not url and host:
                    url = host + "/ai-gateway"
                if not url:
                    raise _Fatal("Databricks address missing: set DATABRICKS_HOST in .env, "
                                 "or [databricks] host / gateway_url")
                url = _https(url).rstrip("/")
                out["base_url"] = url if url.endswith("/mlflow/v1") else url + "/mlflow/v1"
            else:
                if not host:
                    raise _Fatal("Databricks workspace URL missing: set DATABRICKS_HOST in .env or [databricks] host")
                out["base_url"] = host + "/serving-endpoints"
        if "<" in out["base_url"] or "<" in str(m.get("model", "")):
            raise _Fatal("Databricks settings still contain a <placeholder>: fill in the URL and model names")
        out["api_key"], out["api_key_env"] = self._databricks_token(m, db, host), ""
        return out

    def _databricks_token(self, m: dict, db: dict, host: str) -> str:
        cid = os.environ.get(db.get("client_id_env", "DATABRICKS_CLIENT_ID"), "")
        secret = os.environ.get(db.get("client_secret_env", "DATABRICKS_CLIENT_SECRET"), "")
        auth = m.get("auth") or db.get("auth") or ("oauth" if cid and secret else "token")
        if auth == "oauth":
            if not (cid and secret):
                raise _Fatal("Databricks OAuth needs DATABRICKS_CLIENT_ID and DATABRICKS_CLIENT_SECRET (in .env)")
            if not host:
                raise _Fatal("Databricks OAuth needs DATABRICKS_HOST: the token is issued at <host>/oidc/v1/token")
            return self._oauth_token(host, cid, secret, db.get("oauth_scope", "all-apis"))
        env = m.get("api_key_env") or db.get("token_env") or "DATABRICKS_TOKEN"
        token = os.environ.get(env, "") or m.get("api_key", "") or db.get("token", "")
        if not token:
            raise _Fatal(f"Databricks credentials missing: set DATABRICKS_CLIENT_ID + DATABRICKS_CLIENT_SECRET "
                         f"(service principal) or {env} (personal access token) in .env")
        return token

    def _oauth_token(self, host: str, cid: str, secret: str, scope: str) -> str:
        cached = self._oauth.get(host)
        if cached and time.time() < cached[1]:
            return cached[0]
        import base64
        import urllib.parse
        form = {"grant_type": "client_credentials"}
        if scope.strip():  # empty = send no scope and let Databricks use the secret's own scopes
            form["scope"] = scope.strip()
        body = urllib.parse.urlencode(form).encode()
        basic = base64.b64encode(f"{cid}:{secret}".encode()).decode()
        req = urllib.request.Request(f"{host}/oidc/v1/token", data=body, method="POST", headers={
            "Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            snippet = e.read().decode("utf-8", "replace")[:200]
            if e.code in (429,) or e.code >= 500:
                raise _Transient(f"OAuth token request: HTTP {e.code}: {snippet}")
            raise _Fatal(f"OAuth token request refused (HTTP {e.code}) for scope '{scope or '(none)'}'; check that "
                         f"[databricks] oauth_scope matches the scopes chosen when the secret was created, the client "
                         f"ID, the secret, and DATABRICKS_HOST: {snippet}")
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as e:
            raise _Transient(f"OAuth token request: network: {e}")
        token = data.get("access_token")
        if not token:
            raise _Fatal("OAuth token response had no access_token")
        # renew 5 minutes before it expires (tokens usually last an hour)
        self._oauth[host] = (token, time.time() + max(60, int(data.get("expires_in", 3600)) - 300))
        self.log.event("oauth_token", host=host, expires_in=data.get("expires_in"))
        return token

    def _call_scripted(self, name: str, m: dict, role: str, messages: list[dict]) -> tuple[str, int, int]:
        if name not in self._scripts:
            path = self.cfg.resolve(m["script"])
            data = json.loads(path.read_text(encoding="utf-8"))
            self._scripts[name] = {k: list(v) for k, v in data.items()}
        queue = self._scripts[name].get(role)
        if not queue:
            raise _Fatal(f"scripted model has no more replies for role '{role}'")
        item = queue.pop(0)
        text = item if isinstance(item, str) else json.dumps(item)
        tin = sum(estimate_tokens(x["content"]) for x in messages)
        return text, tin, estimate_tokens(text)

    def _call_http(self, m: dict, messages: list[dict]) -> tuple[str, int, int]:
        if not m.get("base_url") or not m.get("model"):
            missing = [f"{k} (set {m[k + '_env']} in .env)" if m.get(k + "_env") else f"{k} (set it in factory.toml)"
                       for k in ("base_url", "model") if not m.get(k)]
            raise _Fatal("model settings missing: " + ", ".join(missing))
        base = m["base_url"].rstrip("/")
        key = os.environ.get(m["api_key_env"], "") if m.get("api_key_env") else m.get("api_key", "")
        if m.get("api_key_env") and not key:
            raise _Fatal(f"{m['api_key_env']} is not set: add it to .env next to factory.toml (see .env.example)")
        body = {
            "model": m["model"],
            "messages": messages,
            "temperature": m.get("temperature", 0.2),
            "max_tokens": m.get("max_tokens", 2048),
        }
        body.update(m.get("extra_body", {}))
        # Some gateways (Groq sits behind Cloudflare) reject urllib's default "Python-urllib" agent with 403 / 1010
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   "User-Agent": "software-factory/1.0"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        req = urllib.request.Request(f"{base}/chat/completions", data=json.dumps(body).encode("utf-8"),
                                     headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=m.get("timeout_sec", 180)) as r:
                data = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            snippet = e.read().decode("utf-8", "replace")[:300]
            if e.code == 429:
                raise _rate_limited(f"HTTP 429: {snippet}", e.headers.get("Retry-After") if e.headers else None)
            if e.code in (408, 409, 425) or e.code >= 500:
                raise _Transient(f"HTTP {e.code}: {snippet}")
            raise _Fatal(f"HTTP {e.code}: {snippet}")
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as e:
            raise _Transient(f"network: {e}")
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise _Transient(f"bad response body: {e}")
        try:
            choice = data["choices"][0]
            msg = choice["message"]
            text = msg.get("content") or ""
            kinds = []
            if isinstance(text, list):  # content parts, e.g. [{"type": "reasoning", ...}, {"type": "text", "text": ...}]
                kinds = [p.get("type") for p in text if isinstance(p, dict)]
                text = "".join(p.get("text", "") for p in text
                               if isinstance(p, dict) and p.get("type") in ("text", "output_text"))
        except (KeyError, IndexError, TypeError, AttributeError):
            raise _Transient(f"unexpected response shape: {str(data)[:200]}")
        if not text.strip():
            text = _from_tool_calls(msg)  # some models answer with a native tool call instead of text
        reasoning = _reasoning_text(msg)
        if not text.strip() and '"tool"' in reasoning:
            # gpt-oss on Databricks sometimes writes its request inside its thinking and leaves the answer
            # empty: the request is still there, so use it (the agent picks the JSON action out of the text)
            self.log.event("used_reasoning_content", model=m.get("model"), chars=len(reasoning))
            text = reasoning
        if not text.strip():
            finish = choice.get("finish_reason")
            used = (data.get("usage") or {}).get("completion_tokens")
            limit = body["max_tokens"]
            cap = int(m.get("max_tokens_cap", 16384))
            if finish == "length" and limit < cap:
                # A reasoning model spent its whole allowance thinking and never wrote the answer:
                # the same request would fail the same way, so give it more room once.
                self.log.event("llm_length_retry", model=m.get("model"), max_tokens=limit, new_max_tokens=min(limit * 2, cap))
                return self._call_http({**m, "max_tokens": min(limit * 2, cap)}, messages)
            raise _Transient(f"empty response (finish_reason={finish}, completion_tokens={used}, max_tokens={limit}, "
                             f"content parts={kinds or type(msg.get('content')).__name__}, message fields={sorted(msg)}"
                             + (f", reasoning starts: {reasoning[:240]!r}" if reasoning else "") + ")")
        usage = data.get("usage") or {}
        tin = int(usage.get("prompt_tokens") or sum(estimate_tokens(x["content"]) for x in messages))
        tout = int(usage.get("completion_tokens") or estimate_tokens(text))
        return text, tin, tout