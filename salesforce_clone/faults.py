"""Fault injection so the sync service can be tested against realistic failures.

Configure with the FORCEFIELD_FAULTS environment variable, the /admin/faults
endpoint or the Setup page, e.g. ``rate_limit=0.1,server_error=0.05``.

Faults:
  rate_limit        403 REQUEST_LIMIT_EXCEEDED (how Salesforce signals API limits)
  server_error      503 SERVER_UNAVAILABLE before the request is processed
  commit_then_fail  the write is committed, then a 503 is returned, so the client
                    cannot tell whether it succeeded. This is the case that makes
                    idempotent writes necessary.
  latency_ms        added delay on every API call
"""
from __future__ import annotations

import random
import threading
from dataclasses import asdict, dataclass


@dataclass
class FaultConfig:
    rate_limit: float = 0.0
    server_error: float = 0.0
    commit_then_fail: float = 0.0
    latency_ms: int = 0


class FaultInjector:
    def __init__(self, config: FaultConfig | None = None, seed: int | None = None):
        self.config = config or FaultConfig()
        self.rng = random.Random(seed)
        self.lock = threading.Lock()
        self.injected: dict[str, int] = {"rate_limit": 0, "server_error": 0, "commit_then_fail": 0}

    @staticmethod
    def parse(spec: str | None) -> FaultConfig:
        cfg = FaultConfig()
        if not spec:
            return cfg
        for part in spec.split(","):
            if "=" not in part:
                continue
            k, v = (s.strip() for s in part.split("=", 1))
            if k == "latency_ms":
                cfg.latency_ms = int(v)
            elif hasattr(cfg, k):
                setattr(cfg, k, max(0.0, min(1.0, float(v))))
        return cfg

    def update(self, **values) -> None:
        with self.lock:
            for k, v in values.items():
                if v is None or not hasattr(self.config, k):
                    continue
                setattr(self.config, k, int(v) if k == "latency_ms" else max(0.0, min(1.0, float(v))))

    def reseed(self, seed: int | None) -> None:
        with self.lock:
            self.rng = random.Random(seed)

    def roll(self, kind: str) -> bool:
        rate = getattr(self.config, kind)
        if rate <= 0:
            return False
        with self.lock:
            hit = self.rng.random() < rate
            if hit:
                self.injected[kind] += 1
        return hit

    def snapshot(self) -> dict:
        return {"config": asdict(self.config), "injected": dict(self.injected)}
