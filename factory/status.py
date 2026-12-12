"""Status reporter. Written by the factory from the run's own numbers, in the same shape for every team.

    # status · team agent-grid · 14:45
    task:      3 of 7 · cleaning costs
    station:   test
    tests:     14 of 16 passing
    commits:   23 so far
    cost:      $0.84 so far
    stuck on:  nothing
"""
from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class RunState:
    team: str
    run_id: str
    stage: str = "starting"
    task_index: int = 0
    task_total: int = 0
    task_title: str = "-"
    station: str = "intake"
    tests_pass: int = 0
    tests_total: int = 0
    commits: int = 0
    stuck_on: str = "nothing"
    done: bool = False
    outcome: str = ""
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def set(self, **kw) -> None:
        with self._lock:
            for k, v in kw.items():
                setattr(self, k, v)


class StatusReporter:
    def __init__(self, state: RunState, log, run_dir: Path, interval: int):
        self.state, self.log, self.dir, self.interval = state, log, Path(run_dir), max(1, int(interval))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def render(self) -> str:
        s = self.state
        task = f"{s.task_index} of {s.task_total} · {s.task_title}" if s.task_total else "planning"
        return "\n".join([
            f"# status · team {s.team} · {time.strftime('%H:%M')}",
            f"task:      {task}",
            f"station:   {s.station}",
            f"tests:     {s.tests_pass} of {s.tests_total} passing",
            f"commits:   {s.commits} so far",
            f"cost:      ${self.log.cost:.2f} so far",
            f"stuck on:  {s.stuck_on}",
        ]) + "\n"

    def write(self) -> None:
        text = self.render()
        tmp = self.dir / "status.md.tmp"
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, self.dir / "status.md")
        with open(self.dir / "status-history.md", "a", encoding="utf-8") as f:
            f.write(text + "\n")
        extra = {"stage": self.state.stage, "done": self.state.done, "outcome": self.state.outcome,
                 **self.log.usage_summary()}
        (self.dir / "status.json").write_text(json.dumps(extra, indent=2), encoding="utf-8")

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            self.write()

    def start(self) -> None:
        self.write()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.write()
