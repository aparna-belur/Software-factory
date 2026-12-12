"""The agent loop. One JSON action per turn works with any chat model - no native tool-calling needed.

Token savers: old turns are trimmed to a stub, tool output is capped, sessions have a step cap, and
the only thing that leaves a session is a short `finish` result.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from .llm import LLM
from .runlog import RunLog
from .tools import Tools

_FENCE = re.compile(r"```[a-zA-Z0-9_+.-]*[ \t]*\r?\n(.*?)```", re.S)
_META_KEYS = {"tool", "action", "name", "args", "arguments", "input", "parameters", "thought", "reasoning"}


def _json_objects(text: str):
    dec = json.JSONDecoder()
    i, tries = 0, 0
    while tries < 25:
        i = text.find("{", i)
        if i < 0:
            return
        tries += 1
        try:
            obj, end = dec.raw_decode(text[i:])
        except ValueError:
            i += 1
            continue
        yield obj
        i += end


def parse_action(text: str) -> dict | None:
    """Find the first JSON object that names a tool. Tolerates prose, code fences and key aliases.

    If no object names a tool, fall back to an object of bare arguments and work out the tool from
    them (see infer_tool). gpt-oss on Databricks does this: its own format keeps the tool name outside
    the text, so only the arguments arrive, e.g. {"path": "calc.py", "line_start": 1, "line_end": 400}.
    """
    bare = []
    for obj in _json_objects(text):
        if not isinstance(obj, dict):
            continue
        tool = obj.get("tool") or obj.get("action") or obj.get("name")
        if isinstance(tool, str) and not (set(obj) == {"name"}):
            args = next((obj[k] for k in ("args", "arguments", "input", "parameters")
                         if isinstance(obj.get(k), dict)), None)
            if args is None:
                args = {k: v for k, v in obj.items() if k not in _META_KEYS}
            return {"tool": tool, "args": args}
        bare.append(obj)
    for obj in reversed(bare):  # the request usually comes last, after the thinking
        tool = infer_tool(obj)
        if tool:
            return {"tool": tool, "args": obj if tool != "finish" or "result" in obj else {"result": obj},
                    "inferred": True}
    return None


_RESULT_KEYS = {"summary", "acceptance", "tasks", "approach", "verdict", "questions", "in_scope"}


def infer_tool(args: dict) -> str | None:
    """Which tool a bare argument object is meant for, judged by its argument names."""
    k = set(args)
    if "result" in k:
        return "finish"
    if k & {"cmd", "command"}:
        return "run"
    if "pattern" in k:
        return "grep"
    if {"old", "new"} <= k:
        return "replace_in_file"
    if "content" in k and k & {"path", "file", "filepath"}:
        return "write_file"
    if k == {"name"}:
        return "load_skill"
    if k & {"start", "end", "line_start", "line_end", "start_line", "end_line", "offset", "limit"}:
        return "read_file"
    if "depth" in k:
        return "list_dir"
    if k & {"path", "file", "filepath"}:
        p = str(args.get("path") or args.get("file") or args.get("filepath"))
        last = p.replace("\\", "/").rstrip("/").split("/")[-1]
        return "read_file" if "." in last.strip(".") else "list_dir"
    if k & _RESULT_KEYS:  # a final result written without the finish wrapper
        return "finish"
    return None


def fenced_content(text: str) -> str | None:
    """First fenced block that is not itself the JSON action (used when write_file has no content)."""
    for m in _FENCE.finditer(text):
        body = m.group(1)
        if '"tool"' in body and parse_action(body):
            continue
        return body
    return None


@dataclass
class AgentResult:
    ok: bool
    result: object = None
    steps: int = 0
    reason: str = ""
    transcript: list = field(default_factory=list)


def _compress(messages: list[dict], keep: int, stub: int = 240) -> list[dict]:
    if len(messages) <= keep + 2:
        return messages
    mid = []
    for m in messages[2:-keep]:
        c = m["content"]
        mid.append({**m, "content": c if len(c) <= stub else c[:stub] + " ...[older turn trimmed]"})
    return messages[:2] + mid + messages[-keep:]


def run_agent(role: str, llm: LLM, tools: Tools, system: str, user: str, cfg, log: RunLog) -> AgentResult:
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    invalid = 0
    for step in range(1, cfg.get("max_agent_steps") + 1):
        text = llm.chat(role, _compress(messages, cfg.get("history_keep_full")))
        messages.append({"role": "assistant", "content": text})
        action = parse_action(text)
        if action is None:
            invalid += 1
            log.event("agent_invalid_reply", role=role, step=step, sample=text[:200])
            if invalid >= 3:
                return AgentResult(False, None, step, "model kept replying without a valid JSON action")
            messages.append({"role": "user", "content": 'Invalid reply. Answer with ONE JSON object like {"tool": "read_file", "args": {"path": "x"}}.'})
            continue
        invalid = 0
        name, args = action["tool"], action["args"]
        if action.get("inferred"):
            log.event("agent_inferred_tool", role=role, step=step, tool=name, keys=sorted(args) if isinstance(args, dict) else [])
        if name == "write_file" and not (isinstance(args, dict) and isinstance(args.get("content"), str)):
            body = fenced_content(text)
            if body is not None and isinstance(args, dict):
                args["content"] = body
        if name == "finish":
            res = args.get("result", args) if isinstance(args, dict) else args
            log.event("agent_finish", role=role, steps=step)
            return AgentResult(True, res, step, transcript=messages)
        obs = tools.call(name, args)
        log.event("tool", role=role, step=step, tool=name,
                  args={k: (str(v)[:120]) for k, v in (args.items() if isinstance(args, dict) else [])},
                  ok=not obs.startswith("ERROR"))
        messages.append({"role": "user", "content": "OBSERVATION:\n" + obs})
    return AgentResult(False, None, cfg.get("max_agent_steps"), "step limit reached", messages)
