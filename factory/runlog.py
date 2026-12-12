"""Append-only event log plus token/cost accounting. This is the audit trail the rules ask for."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path


class RunLog:
    def __init__(self, run_dir: Path):
        self.dir = Path(run_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.events_path = self.dir / "events.jsonl"
        self._lock = threading.Lock()
        self.t0 = time.time()
        self.tokens_in = 0
        self.tokens_out = 0
        self.cost = 0.0
        self.llm_calls = 0
        self.by_role: dict[str, dict] = {}
        self.by_phase: dict[str, dict] = {}
        self.by_model: dict[str, dict] = {}
        self.phase = "setup"            # set by the pipeline; stamped on every event

    def event(self, kind: str, **data) -> None:
        rec = {"t": round(time.time() - self.t0, 2), "phase": self.phase, "kind": kind, **data}
        line = json.dumps(rec, ensure_ascii=False, default=str)
        with self._lock, open(self.events_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def add_usage(self, role: str, model: str, tin: int, tout: int, cost: float, ms: int, *,
                  provider: str = "", model_id: str = "", price_in: float = 0.0, price_out: float = 0.0) -> None:
        with self._lock:
            self.tokens_in += tin
            self.tokens_out += tout
            self.cost += cost
            self.llm_calls += 1
            for table, key in ((self.by_role, role), (self.by_phase, self.phase), (self.by_model, model)):
                r = table.setdefault(key, {"calls": 0, "tokens_in": 0, "tokens_out": 0, "cost": 0.0})
                r["calls"] += 1
                r["tokens_in"] += tin
                r["tokens_out"] += tout
                r["cost"] += cost
            if model in self.by_model:
                self.by_model[model].update(provider=provider, model_id=model_id,
                                            price_in_per_m=price_in, price_out_per_m=price_out)
        self.event("llm_call", role=role, model=model, provider=provider, model_id=model_id,
                   tokens_in=tin, tokens_out=tout, price_in_per_m=price_in, price_out_per_m=price_out,
                   cost=round(cost, 6), ms=ms)

    def total_tokens(self) -> int:
        return self.tokens_in + self.tokens_out

    def usage_summary(self) -> dict:
        return {
            "llm_calls": self.llm_calls,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "cost_usd": round(self.cost, 4),
            "by_role": self.by_role,
            "by_phase": self.by_phase,
            "by_model": self.by_model,
            "elapsed_sec": round(time.time() - self.t0),
        }
